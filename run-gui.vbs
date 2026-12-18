Option Explicit
' Pure ASCII detached launcher for Cloud Video Render Studio (no console window)

Dim fso, shell, scriptDir, pywPath, mainPy, cmd, defaultPort, activePort, baseUrl
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
defaultPort = 18815

Function ReadRuntimePort(dirPath)
    On Error Resume Next
    Dim infoPath, ts, text, re, matches
    infoPath = fso.BuildPath(dirPath, "data\gui_runtime.json")
    If Not fso.FileExists(infoPath) Then
        ReadRuntimePort = 0
        Exit Function
    End If
    Set ts = fso.OpenTextFile(infoPath, 1, False)
    text = ts.ReadAll
    ts.Close
    Set re = New RegExp
    re.Pattern = """port""\s*:\s*(\d+)"
    re.IgnoreCase = True
    Set matches = re.Execute(text)
    If matches.Count > 0 Then
        ReadRuntimePort = CLng(matches(0).SubMatches(0))
    Else
        ReadRuntimePort = 0
    End If
    Err.Clear
End Function

Function ProbeHealth(url)
    On Error Resume Next
    Dim http
    Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
    http.SetTimeouts 1000, 1000, 1500, 1500
    http.Open "GET", url & "/api/health", False
    http.Send
    If Err.Number = 0 And http.Status = 200 Then
        If InStr(1, http.ResponseText, "cloud-video-render", vbTextCompare) > 0 Then
            ProbeHealth = True
            Exit Function
        End If
    End If
    Err.Clear
    ProbeHealth = False
End Function

Sub TriggerOpenGui(url)
    On Error Resume Next
    Dim http
    Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
    http.SetTimeouts 1000, 1000, 2000, 2000
    http.Open "POST", url & "/api/system/open-gui", False
    http.Send
    Err.Clear
End Sub

activePort = ReadRuntimePort(scriptDir)
If activePort > 0 Then
    baseUrl = "http://127.0.0.1:" & CStr(activePort)
    If ProbeHealth(baseUrl) Then
        TriggerOpenGui baseUrl
        WScript.Quit 0
    End If
End If

If activePort <> defaultPort Then
    baseUrl = "http://127.0.0.1:" & CStr(defaultPort)
    If ProbeHealth(baseUrl) Then
        TriggerOpenGui baseUrl
        WScript.Quit 0
    End If
End If

pywPath = fso.BuildPath(scriptDir, ".venv\Scripts\pythonw.exe")
If Not fso.FileExists(pywPath) Then
    pywPath = fso.BuildPath(scriptDir, ".venv\Scripts\python.exe")
End If
mainPy = fso.BuildPath(scriptDir, "src\main.py")

If Not fso.FileExists(pywPath) Or Not fso.FileExists(mainPy) Then
    MsgBox "Virtual environment not initialized. Please run install.ps1 first.", vbExclamation, "Cloud Video Render Studio"
    WScript.Quit 1
End If

cmd = fso.GetFile(pywPath).ShortPath & " " & fso.GetFile(mainPy).ShortPath & " gui"
shell.Run cmd, 0, False
WScript.Quit 0
