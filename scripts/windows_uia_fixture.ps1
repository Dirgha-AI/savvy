# Deterministic WinForms window used as the Windows UIA acceptance fixture.
# Exposes one label, one text box, one button and one check box so the live
# UIA walk has known accessible names to find. Closes after -Seconds.
param([int]$Seconds = 60)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = 'Savvy UIA Acceptance Fixture'
$form.StartPosition = 'CenterScreen'
$form.TopMost = $true
$form.Width = 440
$form.Height = 260

$label = New-Object System.Windows.Forms.Label
$label.Text = 'Hello from Windows UIA'
$label.AutoSize = $true
$label.Location = New-Object System.Drawing.Point(16, 16)

$box = New-Object System.Windows.Forms.TextBox
$box.Location = New-Object System.Drawing.Point(16, 52)
$box.Width = 380

$button = New-Object System.Windows.Forms.Button
$button.Text = 'Press Me'
$button.Location = New-Object System.Drawing.Point(16, 96)
$button.Width = 120
$button.Add_Click({ $label.Text = 'Button clicked' })

$check = New-Object System.Windows.Forms.CheckBox
$check.Text = 'A checkbox'
$check.Location = New-Object System.Drawing.Point(16, 140)

$form.Controls.AddRange(@($label, $box, $button, $check))

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = [Math]::Max(1, $Seconds) * 1000
$timer.Add_Tick({ $timer.Stop(); $form.Close() })
$timer.Start()

[void][System.Windows.Forms.Application]::Run($form)
