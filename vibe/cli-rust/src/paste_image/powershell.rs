//! The PowerShell script that prints the Windows clipboard; on the text-paste key, text wins over an attached bitmap.

use base64::Engine;

const SCRIPT: &str = r#"$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$clipboard = [Windows.Forms.Clipboard]
$files = $clipboard::GetFileDropList()
if ($files.Count -gt 0) { 'files'; $files; exit }
$hasText = $clipboard::ContainsText()
if ($text -and $hasText) { 'text'; $clipboard::GetText(); exit }
$png = $clipboard::GetData('PNG')
$stream = [IO.MemoryStream]::new()
if ($png -is [IO.Stream]) { $png.CopyTo($stream) }
elseif ($image = $clipboard::GetImage()) { $image.Save($stream, [Drawing.Imaging.ImageFormat]::Png) }
if ($stream.Length -gt 0) { 'image'; [Convert]::ToBase64String($stream.ToArray()); exit }
'empty'"#;

/// The script as `-EncodedCommand` takes it: UTF-16LE in base64, so no quoting can break it.
pub fn encoded_script(text: bool) -> String {
    let script = format!("$text = ${text}\n{SCRIPT}");
    let utf16: Vec<u8> = script.encode_utf16().flat_map(u16::to_le_bytes).collect();
    base64::engine::general_purpose::STANDARD.encode(utf16)
}
