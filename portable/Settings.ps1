$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
$Root = Split-Path -Parent $PSScriptRoot
$File = Join-Path $Root 'data\settings.json'
$Chinese = [Globalization.CultureInfo]::CurrentUICulture.TwoLetterISOLanguageName -eq 'zh'

function Label-For($English, $ChineseText) {
    if ($Chinese) { return $ChineseText }
    return $English
}

$Data = @{}
try {
    if (Test-Path -LiteralPath $File) {
        $Json = Get-Content -LiteralPath $File -Encoding UTF8 -Raw | ConvertFrom-Json
        if ($null -eq $Json -or $Json -isnot [PSCustomObject]) { throw 'Expected a JSON object.' }
        $Json.PSObject.Properties | ForEach-Object { $Data[$_.Name] = $_.Value }
    }
} catch {
    [void][System.Windows.Forms.MessageBox]::Show("$(Label-For 'Could not read settings' '无法读取设置')`n$File`n$($_.Exception.Message)", 'Unlimited-SVG')
    exit 1
}

$Form = New-Object Windows.Forms.Form
$Form.Text = Label-For 'Unlimited-SVG settings' 'Unlimited-SVG 设置'
$Form.ClientSize = New-Object Drawing.Size(720,355)
$Form.StartPosition = 'CenterScreen'
$Form.Font = New-Object Drawing.Font('Segoe UI',10)
$Tabs = New-Object Windows.Forms.TabControl
$Tabs.SetBounds(14,12,692,286)
$Models = New-Object Windows.Forms.TabPage((Label-For 'Model paths' '模型路径'))
$Updates = New-Object Windows.Forms.TabPage((Label-For 'Updates' '更新'))
$Tabs.Controls.AddRange(@($Models,$Updates))
$Form.Controls.Add($Tabs)

function Full-Path($Value) {
    $Value = [Environment]::ExpandEnvironmentVariables($Value)
    if ($Value.StartsWith('~\') -or $Value.StartsWith('~/')) {
        $Value = Join-Path ([Environment]::GetFolderPath('UserProfile')) $Value.Substring(2)
    }
    if (![IO.Path]::IsPathRooted($Value)) { $Value = Join-Path $Root $Value }
    return [IO.Path]::GetFullPath($Value)
}

function Add-Field($Page, $Label, $Key, $Y, $Picker) {
    $Caption = New-Object Windows.Forms.Label
    $Caption.Text = $Label
    $Caption.SetBounds(15,$Y,650,24)
    $Box = New-Object Windows.Forms.TextBox
    $Width = if ($Picker -eq 'model') { 460 } elseif ($Picker) { 555 } else { 647 }
    $Box.SetBounds(15,($Y+25),$Width,28)
    $Box.Text = [string]$Data[$Key]
    $Box.AccessibleName = $Label
    $Page.Controls.AddRange(@($Caption,$Box))
    $Kinds = if ($Picker -eq 'model') { @('folder','model') } elseif ($Picker) { @($Picker) } else { @() }
    foreach ($Kind in $Kinds) {
        $Button = New-Object Windows.Forms.Button
        $Left = if ($Picker -eq 'model' -and $Kind -eq 'folder') { 481 } else { 574 }
        $Button.SetBounds($Left,($Y+24),88,28)
        $Button.Text = if ($Kind -eq 'folder') { Label-For 'Folder…' '选文件夹…' } else { Label-For 'File…' '选文件…' }
        $Button.Tag = @{Box=$Box; Kind=$Kind}
        $Button.Add_Click({
            param($sender,$eventArgs)
            $Control = $sender.Tag.Box
            if ($sender.Tag.Kind -eq 'folder') {
                $Dialog = New-Object Windows.Forms.FolderBrowserDialog
                $Dialog.ShowNewFolderButton = $true
                if ($Control.Text -and (Test-Path -LiteralPath $Control.Text -PathType Container)) { $Dialog.SelectedPath = $Control.Text }
                if ($Dialog.ShowDialog() -eq 'OK') { $Control.Text = $Dialog.SelectedPath }
            } else {
                $Dialog = New-Object Windows.Forms.OpenFileDialog
                $Dialog.Filter = if ($sender.Tag.Kind -eq 'yaml') { 'ComfyUI path configuration (*.yaml;*.yml)|*.yaml;*.yml' } else { 'Unlimited-SVG checkpoint (*.safetensors;*.safetensors.index.json)|*.safetensors;*.safetensors.index.json' }
                if ($Dialog.ShowDialog() -eq 'OK') { $Control.Text = $Dialog.FileName }
            }
            $Dialog.Dispose()
        })
        $Page.Controls.Add($Button)
    }
    return $Box
}

$Model = Add-Field $Models (Label-For 'Unlimited-SVG model folder or checkpoint' 'Unlimited-SVG 模型目录或权重文件') 'model_path' 12 'model'
$Library = Add-Field $Models (Label-For 'Shared ComfyUI models directory' 'ComfyUI 共享模型总目录') 'comfy_model_root' 76 'folder'
$Extra = Add-Field $Models (Label-For 'Existing extra_model_paths.yaml (optional)' '已有的 extra_model_paths.yaml（可选）') 'extra_model_paths_yaml' 140 'yaml'
$PathHint = New-Object Windows.Forms.Label
$PathHint.Text = Label-For 'An empty model path uses models\unlimited_svg. Restart ComfyUI after changing paths.' '模型路径留空时使用 models\unlimited_svg。更改路径后请重启 ComfyUI。'
$PathHint.SetBounds(15,207,650,33)
$Models.Controls.Add($PathHint)

$Repo = Add-Field $Updates 'GitHub repository (owner/name)' 'github_repository' 12 $null
$Key = Add-Field $Updates (Label-For 'Release public key (base64)' '发布公钥（Base64）') 'release_public_key' 76 $null
$Check = New-Object Windows.Forms.CheckBox
$Check.SetBounds(15,146,300,25)
$Check.Text = Label-For 'Check for updates on launch' '启动时检查更新'
$Check.Checked = !$Data.ContainsKey('check_updates') -or $Data['check_updates']
$Auto = New-Object Windows.Forms.CheckBox
$Auto.SetBounds(15,176,350,25)
$Auto.Text = Label-For 'Automatically download signed updates' '自动下载已签名的更新'
$Auto.Checked = [bool]$Data['auto_update']
if ($Auto.Checked) { $Check.Checked = $true }
$Auto.Add_CheckedChanged({ if ($Auto.Checked) { $Check.Checked = $true } })
$Check.Add_CheckedChanged({ if (!$Check.Checked) { $Auto.Checked = $false } })
$Mirror = New-Object Windows.Forms.CheckBox
$Mirror.SetBounds(15,206,440,25)
$Mirror.Text = Label-For 'Prefer ModelScope when downloading the official model' '下载官方模型时优先使用魔搭'
$Mirror.Checked = $Data['model_source'] -eq 'modelscope'
$Updates.Controls.AddRange(@($Check,$Auto,$Mirror))

$Save = New-Object Windows.Forms.Button
$Save.SetBounds(568,310,135,33)
$Save.Text = Label-For 'Save settings' '保存设置'
$Save.Add_Click({
    try {
        foreach ($Field in @(@{Box=$Model; Kind='model'; Tab=$Models}, @{Box=$Library; Kind='folder'; Tab=$Models}, @{Box=$Extra; Kind='yaml'; Tab=$Models})) {
            $Text = $Field.Box.Text.Trim()
            if (!$Text) { continue }
            $Path = Full-Path $Text
            $IsFolder = Test-Path -LiteralPath $Path -PathType Container
            $IsFile = Test-Path -LiteralPath $Path -PathType Leaf
            $Valid = switch ($Field.Kind) {
                'model' { $IsFolder -or ($IsFile -and $Path -match '\.safetensors(\.index\.json)?$') }
                'folder' { $IsFolder }
                'yaml' { $IsFile -and $Path -match '\.ya?ml$' }
            }
            if (!$Valid) {
                $Tabs.SelectedTab = $Field.Tab
                $Field.Box.Focus()
                throw "$(Label-For 'Choose an existing location for' '请选择有效路径') $($Field.Box.AccessibleName)`n$Path"
            }
        }
        if ($Repo.Text.Trim() -and $Repo.Text.Trim() -notmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$') {
            $Tabs.SelectedTab = $Updates
            $Repo.Focus()
            throw (Label-For 'Use owner/name for the GitHub repository.' 'GitHub 仓库请填写 owner/name。')
        }
        if ($Key.Text.Trim()) {
            $Tabs.SelectedTab = $Updates
            if ($Key.Text.Trim() -notmatch '^[A-Za-z0-9+/]{43}=$' -or [Convert]::FromBase64String($Key.Text.Trim()).Length -ne 32) {
                $Key.Focus()
                throw (Label-For 'Enter a Base64-encoded 32-byte Ed25519 public key.' '请输入 32 字节 Ed25519 公钥的 Base64 文本。')
            }
        }
        $Data['model_path'] = $Model.Text.Trim()
        $Data['comfy_model_root'] = $Library.Text.Trim()
        $Data['extra_model_paths_yaml'] = $Extra.Text.Trim()
        $Data['github_repository'] = $Repo.Text.Trim()
        $Data['release_public_key'] = $Key.Text.Trim()
        $Data['check_updates'] = $Check.Checked
        $Data['auto_update'] = $Auto.Checked
        $Data['model_source'] = if ($Mirror.Checked) { 'modelscope' } else { 'huggingface' }
        New-Item -ItemType Directory -Path (Split-Path -Parent $File) -Force | Out-Null
        $Temp = $File + '.' + [Guid]::NewGuid().ToString('N') + '.new'
        [IO.File]::WriteAllText($Temp, ($Data | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
        if (Test-Path -LiteralPath $File) {
            [IO.File]::Replace($Temp, $File, ($Temp + '.previous'))
            [IO.File]::Delete($Temp + '.previous')
        } else { [IO.File]::Move($Temp,$File) }
        [void][System.Windows.Forms.MessageBox]::Show((Label-For 'Settings saved. Restart ComfyUI to apply path changes.' '已保存设置。更改的路径将在重启后生效。'), 'Unlimited-SVG')
        $Form.Close()
    } catch {
        [void][System.Windows.Forms.MessageBox]::Show($_.Exception.Message, (Label-For 'Check settings' '请检查设置'))
    }
})
$Form.Controls.Add($Save)
$Form.AcceptButton = $Save
[void]$Form.ShowDialog()
