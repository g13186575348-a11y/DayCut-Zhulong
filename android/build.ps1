$ErrorActionPreference='Stop'
# DayCut Android build on jy: Android SDK build-tools, no Gradle download.
$root=$PSScriptRoot
$sdk='C:\Android\sdk'
$bt="$sdk\build-tools\36.0.0"
$jar="$sdk\platforms\android-36\android.jar"
Set-Location $root
Remove-Item -Recurse -Force classes,dex,compiled,base.apk,unsigned.apk,aligned.apk -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force classes,dex,compiled | Out-Null
$srcs = Get-ChildItem -Recurse src -Filter *.java | ForEach-Object FullName
& javac -encoding UTF-8 -cp "$jar" -d classes $srcs
if ($LASTEXITCODE) { throw "javac $LASTEXITCODE" }
$classFiles = Get-ChildItem -Recurse classes -Filter *.class | ForEach-Object FullName
& "$bt\d8.bat" --lib $jar --output dex $classFiles
if ($LASTEXITCODE) { throw "d8 $LASTEXITCODE" }
& "$bt\aapt2.exe" compile --dir res -o compiled\res.zip
if ($LASTEXITCODE) { throw "aapt2 compile $LASTEXITCODE" }
& "$bt\aapt2.exe" link -o base.apk -I $jar --manifest AndroidManifest.xml -A assets `
  --version-code 321 --version-name 3.2.1 compiled\res.zip
if ($LASTEXITCODE) { throw "aapt2 link $LASTEXITCODE" }
Copy-Item base.apk unsigned.apk
& jar uf unsigned.apk -C dex classes.dex
& "$bt\zipalign.exe" -f -p 4 unsigned.apk aligned.apk
if ($LASTEXITCODE) { throw "zipalign $LASTEXITCODE" }
if (-not (Test-Path daycut.keystore)) {
  & keytool -genkeypair -keystore daycut.keystore -alias daycut -keyalg RSA `
    -keysize 2048 -validity 10000 -storepass daycut -keypass daycut `
    -dname "CN=DayCut,O=gao,C=CN"
}
& "$bt\apksigner.bat" sign --ks daycut.keystore --ks-pass pass:daycut `
  --key-pass pass:daycut --out DayCut-v3.2.1.apk aligned.apk
if ($LASTEXITCODE) { throw "apksigner $LASTEXITCODE" }
& "$bt\apksigner.bat" verify --print-certs DayCut-v3.2.1.apk | Select-Object -First 3
Get-Item DayCut-v3.2.1.apk | Select-Object Name,Length
Get-FileHash DayCut-v3.2.1.apk -Algorithm SHA256
Write-Output 'BUILD_OK'
