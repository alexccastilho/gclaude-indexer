' GClaude Indexer - entry point for the desktop shortcut (no
' console window flashing when opening the system).
'
' If the virtual environment already exists on this machine, starts
' everything (Indexer.bat, which in turn already uses pythonw.exe for the
' server) with no window shown. The first time, when the installer still
' needs to run (it can take a while and can fail), leaves the window
' visible -- running the installer hidden would mean the user never sees
' an error or gets to dismiss the .bat file's error pause.
'
' Forwards the optional "--cpu-sensor" flag to the .bat,
' which is what the shortcut
' passes. Recognised by name and re-emitted as a literal, never
' concatenated from what came in: this string ends up on a command line, and
' an allow-list of exactly one known flag is the cheapest way to be sure
' nothing else can ever get there. Anything else on the command line is
' ignored, and ignoring it opens the system normally -- the same thing that
' happens with no arguments at all.
Set objShell = CreateObject("WScript.Shell")
Set objFSO = CreateObject("Scripting.FileSystemObject")

ScriptFolder = objFSO.GetParentFolderName(WScript.ScriptFullName)
BatPath = ScriptFolder & "\Indexer.bat"
VenvPythonPath = objShell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\GClaudeIndexer\venv\Scripts\python.exe"

ExtraArgument = ""
If WScript.Arguments.Count > 0 Then
    If LCase(WScript.Arguments(0)) = "--cpu-sensor" Then
        ExtraArgument = " --cpu-sensor"
    End If
End If

CommandLine = """" & BatPath & """" & ExtraArgument

' An environment made with another Python is made again by the installer,
' so the window stays visible then too. The version is the one
' install.ps1 requires; "version_info" is how virtualenv and uv write it
' (same rule as launcher.py).
VenvReady = False
VenvConfigPath = objShell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\GClaudeIndexer\venv\pyvenv.cfg"
If objFSO.FileExists(VenvPythonPath) And objFSO.FileExists(VenvConfigPath) Then
    Set objConfig = objFSO.OpenTextFile(VenvConfigPath, 1)
    If Not objConfig.AtEndOfStream Then
        ConfigText = vbLf & Replace(objConfig.ReadAll, vbCr, "")
        If InStr(1, ConfigText, vbLf & "version = 3.14.", vbBinaryCompare) > 0 _
                Or InStr(1, ConfigText, vbLf & "version_info = 3.14.", vbBinaryCompare) > 0 Then
            VenvReady = True
        End If
    End If
    objConfig.Close
End If

If VenvReady Then
    objShell.Run CommandLine, 0, False
Else
    objShell.Run CommandLine, 1, False
End If
