Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "<WORKSPACE>\agentworkplace3\scheduler"
sh.Run """C:\py\pythonw.exe"" -I -X utf8 ""<WORKSPACE>\agentworkplace3\scheduler\rotate.py"" --no-usergate", 0, False
