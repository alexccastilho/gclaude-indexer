# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Kaggle through its official API (the one the `kaggle` command uses), with
the standard library only: who the token belongs to, the weekly GPU quota, a
private dataset with the job, a private notebook that runs it, the answer
file, and the deletion of both.

A run is written down (`remote_record`) before anything is created, so that
`delete_forgotten_runs` can finish the cleaning after a crash.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import cloud_secrets, remote_record

API = "https://api.kaggle.com/v1"
ANSWER_FILE = "answers.json"
JOB_FILE = "job.bin"  # not .zip: Kaggle unpacks those by itself
MAX_LIST_PAGES = 50


class KaggleError(Exception):
    """`code`: the HTTP status, 0 when there was none."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class TokenRefused(KaggleError):
    """No token on this computer, or Kaggle does not accept it."""


def _open(request: urllib.request.Request, where: str, timeout: int) -> bytes:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        found = re.search(r'"message"\s*:\s*"([^"]{1,200})', detail)
        kind = TokenRefused if exc.code == 401 else KaggleError
        raise kind(f"{where}: HTTP {exc.code} {found.group(1) if found else ''}".strip(), exc.code) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise KaggleError(f"{where}: {type(exc).__name__}") from None


class AccountTooNew(KaggleError):
    """Kaggle does not let a recent account run notebooks yet."""


def dataset_name(slug: str) -> str:
    """Kaggle refuses a notebook with the title of a dataset."""
    return f"{slug}-data"


class Account:
    """The user of the token kept on this computer (or of `token`)."""

    def __init__(self, token: str | None = None):
        self._token = token or cloud_secrets.load(cloud_secrets.KAGGLE_TOKEN)
        if not self._token:
            raise TokenRefused("no token")
        owner = self.call("security.OAuthService/IntrospectToken", {"token": self._token})
        self.user = str(owner.get("username") or "")
        if not self.user or not owner.get("active", True):
            raise TokenRefused("token not active")

    def call(self, method: str, body: dict) -> dict:
        request = urllib.request.Request(
            f"{API}/{method}", data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        where = method.rsplit("/", 1)[1]
        raw = _open(request, where, 120)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            raise KaggleError(f"{where}: unexpected answer") from None
        # Some refusals come inside a 200.
        if isinstance(data.get("code"), int) and data["code"] >= 400:
            raise KaggleError(f"{where}: {str(data.get('message'))[:200]}", data["code"])
        return data

    def gpu_hours_left(self) -> float | None:
        """Of this week; `None` when Kaggle does not say."""
        quota = self.call("kernels.KernelsApiService/GetAcceleratorQuotaStatistics", {}).get("gpuQuota") or {}
        used, allowed = _seconds(quota.get("timeUsed")), _seconds(quota.get("totalTimeAllowed"))
        return None if allowed is None else max(0.0, allowed - (used or 0.0)) / 3600

    def create_dataset(self, slug: str, data: bytes) -> None:
        blob = self.call("blobs.BlobApiService/StartBlobUpload", {
            "type": "DATASET", "name": JOB_FILE, "contentLength": len(data),
            "lastModifiedEpochSeconds": int(time.time()),
        })
        _checked_https(blob["createUrl"])
        _open(urllib.request.Request(blob["createUrl"], data=data, method="PUT"), "upload", 900)
        answer = self.call("datasets.DatasetApiService/CreateDataset", {
            "ownerSlug": self.user, "slug": dataset_name(slug), "title": dataset_name(slug), "licenseName": "other", "isPrivate": True,
            "files": [{"token": blob["token"]}],
        })
        if answer.get("error"):
            raise KaggleError(f"CreateDataset: {str(answer['error'])[:200]}")

    def dataset_ready(self, slug: str) -> bool:
        status = self.call(
            "datasets.DatasetApiService/GetDatasetStatus", {"ownerSlug": self.user, "datasetSlug": dataset_name(slug)}
        ).get("status")
        if str(status).upper() == "FAILED":
            raise KaggleError("the dataset could not be prepared")
        return str(status).upper() == "READY"

    def start_notebook(self, slug: str, script: str, seconds: int) -> None:
        answer = self.call("kernels.KernelsApiService/SaveKernel", {
            "slug": f"{self.user}/{slug}", "newTitle": slug, "text": script, "language": "python",
            "kernelType": "script", "isPrivate": True, "enableGpu": True, "enableInternet": True,
            "datasetDataSources": [f"{self.user}/{dataset_name(slug)}"], "machineShape": "NvidiaTeslaT4",
            "sessionTimeoutSeconds": seconds,
        })
        problem = answer.get("error") or answer.get("invalidDatasetSources")
        if "too new" in str(problem):
            raise AccountTooNew(str(problem)[:200])
        if problem:
            raise KaggleError(f"SaveKernel: {str(problem)[:200]}")

    def notebook_status(self, slug: str) -> tuple[str, str]:
        """`QUEUED`, `RUNNING`, `COMPLETE`, `ERROR` or a `CANCEL…`, and the
        reason of a failure."""
        answer = self.call(
            "kernels.KernelsApiService/GetKernelSessionStatus", {"userName": self.user, "kernelSlug": slug}
        )
        return str(answer.get("status") or "QUEUED").upper(), str(answer.get("failureMessage") or "")

    def notebook_answer(self, slug: str) -> bytes | None:
        token = None
        while True:
            body = {"userName": self.user, "kernelSlug": slug, **({"pageToken": token} if token else {})}
            page = self.call("kernels.KernelsApiService/ListKernelSessionOutput", body)
            for file in page.get("files") or []:
                if file.get("fileName") == ANSWER_FILE:
                    _checked_https(file["url"])
                    return _open(urllib.request.Request(file["url"]), "answer", 300)
            token = page.get("nextPageToken")
            if not token:
                return None

    def delete(self, slug: str) -> bool:
        """The notebook first: deleting it ends its session."""
        gone = True
        for method, body, still_there in (
            ("kernels.KernelsApiService/DeleteKernel", {"userName": self.user, "kernelSlug": slug},
             self._notebook_there),
            ("datasets.DatasetApiService/DeleteDataset", {"ownerSlug": self.user, "datasetSlug": dataset_name(slug)},
             self._dataset_there),
        ):
            try:
                answer = self.call(method, body)
                if answer.get("error") or answer.get("errorMessage"):
                    gone = False  # a refusal inside a 200
            except KaggleError as exc:
                # Kaggle says 403 both of something that is not there and of
                # something it will not delete: a second question tells which.
                gone = gone and (exc.code == 404 or (exc.code == 403 and not still_there(slug)))
        return gone

    def _notebook_there(self, slug: str) -> bool:
        """The user's list does not name a private notebook that never ran, so
        this asks for its session: 404 ("no runs") while the notebook exists,
        403 once it is gone. In doubt, yes."""
        try:
            self.notebook_status(slug)
        except KaggleError as exc:
            return exc.code != 403
        return True

    def _dataset_there(self, slug: str) -> bool:
        """Whether the user's own list has it. In doubt, yes."""
        reference, token = f"{self.user}/{dataset_name(slug)}".lower(), None
        try:
            for _ in range(MAX_LIST_PAGES):
                page = self.call("datasets.DatasetApiService/ListDatasets", {
                    "group": "DATASET_SELECTION_GROUP_MY", "pageSize": 100, **({"pageToken": token} if token else {}),
                })
                if any(str(row.get("ref")).lower() == reference for row in page.get("datasets") or []):
                    return True
                token = page.get("nextPageToken")
                if not token:
                    return False
        except KaggleError:
            pass
        return True


def _seconds(value) -> float | None:
    """A duration as the API writes it: `"3600s"` or a number."""
    try:
        return float(str(value).rstrip("s"))
    except ValueError:
        return None


def _checked_https(url: str) -> None:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise KaggleError("the address is not secure")


def delete_forgotten_runs(account: Account | None = None) -> int:
    """Deletes what a run that went down left. Returns how many are left."""
    def delete(slug: str) -> bool:
        nonlocal account
        try:
            account = account or Account()
            return account.delete(slug)
        except KaggleError:
            return False

    return remote_record.clean(remote_record.KAGGLE, delete)
