[Setup]
AppId=VKS.Resident.Collector
AppName=VKS Resident Collector
AppVersion=5.2.0
DefaultDirName={localappdata}\Programs\VKS-Collector
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\output\windows
OutputBaseFilename=VKS-Collector-Setup-x64
Compression=lzma2
SolidCompression=yes
UninstallDisplayIcon={app}\VKS-Collector.exe
[Files]
Source: "..\dist\VKS-Collector\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
[Icons]
Name: "{userprograms}\VKS Resident Collector"; Filename: "{app}\VKS-Collector.exe"
[Run]
Filename: "{app}\VKS-Collector.exe"; Flags: nowait postinstall skipifsilent
[UninstallDelete]
Type: files; Name: "{userstartup}\VKS Resident Collector.lnk"
