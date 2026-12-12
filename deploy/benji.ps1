
# Benji from this laptop:
#     benji                                   the Benji window, in blue: from your home folder it opens
#                                             on hyde over ssh (hyde's files); from any other folder it
#                                             runs on this laptop, in that folder
#     benji -c                                the window, continuing the last conversation (-r: pick one)
#     benji --hyde / benji --here             the window on hyde / on this laptop, wherever you are
#     benji attach                            back to a window on hyde detached with /tmux
#     benji --update                          install or update the window here, copied from hyde,
#                                             and the laptop link (Benji can open things here)
#     benji link                              how the laptop link is doing (its last log lines)
#     benji what quizzes do I have next week  ask Benji something
#     benji "what's on tomorrow?" -a          (-a: Benji also says it out loud, on hyde)
# Quote the question if it has an apostrophe. Set up: docs/terminal.md in ~/benji on hyde.
# jarvis, the old name, does the same.
$BenjiHyde = 'nate@100.71.163.55'
$BenjiWindow = Join-Path $env:LOCALAPPDATA 'Benji'
# A window installed before the rename stays where it is, with its Python environment.
$OldWindow = Join-Path $env:LOCALAPPDATA 'Jarvis'
if (-not (Test-Path $BenjiWindow) -and (Test-Path (Join-Path $OldWindow '.venv'))) { $BenjiWindow = $OldWindow }

function benji {
    $window = '-c', '--continue', '-r', '--resume', '-p', '--prompt', '--model', '--effort', '--mode', '--plain',
              '--thinking', '--log', '--colour', '--color', '--compact', '-h', '--help'
    if ($args.Count -and $args[0] -eq '--update') { Update-BenjiWindow; return }
    if ($args.Count -eq 1 -and $args[0] -eq 'link') { Show-BenjiLink; return }
    $where = ''
    $rest = @($args)
    if ($rest.Count -and $rest[0] -in '--hyde', '--here') {
        $where = $rest[0]
        $rest = @($rest | Select-Object -Skip 1)
    }
    $opening = -not $rest.Count -or $window -contains $rest[0]
    if ($rest.Count -eq 1 -and $rest[0] -eq 'attach') { $where = '--hyde'; $opening = $true }
    if ($opening -and -not $where) {
        # From the home folder (where a new terminal starts) the window opens on hyde; from a
        # folder you've moved to, it opens here, on that folder.
        $here = (Get-Location).ProviderPath.TrimEnd('\')
        $where = if ($here -eq $HOME.TrimEnd('\')) { '--hyde' } else { '--here' }
    }
    if ($opening -and $where -eq '--hyde') {
        # -t gives the window a terminal; each option is single-quoted for hyde's shell.
        $options = ($rest | ForEach-Object { "'" + ($_ -replace "'", "'\''") + "'" }) -join ' '
        ssh -t -o ConnectTimeout=10 $BenjiHyde "~/benji-wrapper/benji-code $options"
        if ($LASTEXITCODE -eq 255) {
            Write-Host "Couldn't reach hyde. Is Tailscale on? benji --here opens the window on this laptop."
        }
        return
    }
    if ($opening) {
        $python = Join-Path $BenjiWindow '.venv\Scripts\python.exe'
        if (-not (Test-Path $python)) {
            Write-Host "The Benji window isn't on this laptop yet: run  benji --update  (it copies it from hyde)"
            return
        }
        $colours = $env:COLORTERM
        $env:COLORTERM = 'truecolor'  # Windows Terminal does 24-bit colour
        $env:BENJI_HYDE = $BenjiHyde  # /benji settings reaches Benji's settings over ssh
        $env:JARVIS_HYDE = $BenjiHyde  # the same, for a window copied before the rename
        try { & $python -X utf8 -I (Join-Path $BenjiWindow 'launch.py') @rest }
        finally { $env:COLORTERM = $colours }
        return
    }
    $aloud = $args -contains '-a'
    $question = ($args | Where-Object { $_ -ne '-a' }) -join ' '
    if (-not $question) { Write-Host 'usage: benji your question [-a]'; return }
    $flag = if ($aloud) { ' -a' } else { '' }
    $OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
    # The question goes on stdin, so no quoting can break on the way through ssh.
    $question | ssh -o ConnectTimeout=10 $BenjiHyde "python3 ~/benji/deploy/ask.py -$flag"
}

function Update-BenjiWindow {
    # The window's code (~/benji-wrapper on hyde) is copied to $BenjiWindow and runs here, on
    # this laptop's Python and Claude Code. Run it again after the window changes on hyde.
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        Write-Host 'Claude Code needs installing here first:  irm https://claude.ai/install.ps1 | iex'
        Write-Host 'then open a new PowerShell, run  claude  once to sign in, and run  benji --update  again.'
        return
    }
    $python = $null
    foreach ($candidate in @('py', '-3'), @('python')) {
        if (Get-Command $candidate[0] -ErrorAction SilentlyContinue) {
            $rest = @($candidate | Select-Object -Skip 1)
            & $candidate[0] @rest -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>$null
            if ($LASTEXITCODE -eq 0) { $python = $candidate; break }
        }
    }
    if (-not $python) {
        Write-Host 'Python 3.10 or newer needs installing here first:  winget install Python.Python.3.12'
        Write-Host 'then open a new PowerShell and run  benji --update  again.'
        return
    }

    # Copy into a fresh folder first, so a failed copy leaves the working window alone.
    New-Item -Force -ItemType Directory $BenjiWindow | Out-Null
    $incoming = Join-Path $BenjiWindow 'incoming'
    Remove-Item -Recurse -Force $incoming -ErrorAction SilentlyContinue
    New-Item -ItemType Directory $incoming | Out-Null
    Write-Host 'Copying the window from hyde...'
    scp -q -r -o ConnectTimeout=10 "${BenjiHyde}:benji-wrapper/benji_code" "${BenjiHyde}:benji-wrapper/launch.py" `
        "${BenjiHyde}:benji-wrapper/requirements.txt" $incoming
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Couldn't copy it from hyde. Is Tailscale on, and does  ssh $BenjiHyde  work?"
        Remove-Item -Recurse -Force $incoming
        return
    }
    # private/: the window's gitignored extras, if hyde has them (benji_code/extras.py)
    scp -q -r -o ConnectTimeout=10 "${BenjiHyde}:benji-wrapper/private" $incoming 2>$null
    foreach ($item in 'benji_code', 'launch.py', 'requirements.txt', 'private') {
        Remove-Item -Recurse -Force (Join-Path $BenjiWindow $item) -ErrorAction SilentlyContinue
        if (Test-Path (Join-Path $incoming $item)) { Move-Item (Join-Path $incoming $item) $BenjiWindow }
    }
    Remove-Item -Recurse -Force $incoming

    $venv = Join-Path $BenjiWindow '.venv'
    if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) {
        Write-Host 'Making its Python environment...'
        $rest = @($python | Select-Object -Skip 1)
        & $python[0] @rest -m venv $venv
        if ($LASTEXITCODE -ne 0) { Write-Host "Couldn't make the Python environment."; return }
    }
    Write-Host 'Installing what it needs...'
    & (Join-Path $venv 'Scripts\python.exe') -m pip install -q --disable-pip-version-check `
        -r (Join-Path $BenjiWindow 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { Write-Host "pip couldn't install the window's packages."; return }
    Write-Host 'Done: benji opens the window here from any folder but your home folder (benji --here: anywhere).'
    Install-BenjiLink
}

function Install-BenjiLink {
    # Benji's laptop link (benji_code\laptop_link.py, copied above): keeps an ssh connection to
    # hyde open so Benji can open things here ("open it on my laptop"). A shortcut in the
    # Startup folder starts it hidden at each login; it's (re)started now too, on the new code.
    $pythonw = Join-Path $BenjiWindow '.venv\Scripts\pythonw.exe'
    $script = Join-Path $BenjiWindow 'benji_code\laptop_link.py'
    if (-not (Test-Path $pythonw) -or -not (Test-Path $script)) {
        Write-Host "The laptop link isn't in the copied window; run  benji --update  again."
        return
    }
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut(
        (Join-Path ([Environment]::GetFolderPath('Startup')) 'Benji laptop link.lnk'))
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = "-I `"$script`" --hyde $BenjiHyde"
    $shortcut.WorkingDirectory = $BenjiWindow
    $shortcut.WindowStyle = 7
    $shortcut.Description = 'Lets Benji on hyde open things on this laptop'
    $shortcut.Save()
    Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*laptop_link.py*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
    Start-Process -FilePath $pythonw -ArgumentList '-I', "`"$script`"", '--hyde', $BenjiHyde -WindowStyle Hidden
    Write-Host 'The laptop link is running, and starts at each login: Benji can open things on this laptop.'
    Write-Host '(benji link  shows how it is doing.)'
}

function Show-BenjiLink {
    $log = Join-Path $env:LOCALAPPDATA 'Benji\laptop-link.log'
    $running = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*laptop_link.py*' }
    if ($running) { Write-Host 'The laptop link is running.' } else { Write-Host "The laptop link isn't running: benji --update  starts it." }
    if (Test-Path $log) { Get-Content $log -Tail 15 }
}

Set-Alias -Name jarvis -Value benji
