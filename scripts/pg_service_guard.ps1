# Shared by the elevated installer and uninstaller. No service mutation here.
function Get-OwnedPgService([string]$name, [string]$data, [string]$root, [string]$account) {
    if (-not $name.Trim() -or $name -match '[\\/*?\[\]''"]') { Fail 'ServiceName 为空或含不支持的字符' }
    $wanted = [IO.Path]::GetFullPath($data).TrimEnd('\')
    $program = [IO.Path]::GetFullPath((Join-Path $root 'bin\pg_ctl.exe'))
    $found = $null
    $rows = Get-CimInstance Win32_Service -Filter "Name='$name' OR PathName LIKE '%pg_ctl%'" -ErrorAction Stop
    foreach ($row in $rows) {
        $exe = [regex]::Match($row.PathName, '(?i)^\s*"?([^"]*?[\\/]pg_ctl(?:\.exe)?)"?\s+runservice\b')
        if (-not $exe.Success) {
            if ($row.Name -eq $name) { Fail "同名服务 $name 不是本实例的 PostgreSQL 服务" }
            continue
        }
        $dirs = [regex]::Matches($row.PathName, '\s(?:-D\s*|--pgdata(?:=|\s+))(?:"([^"]+)"|([^"\s]+))')
        if ($dirs.Count -ne 1) { Fail "无法确认服务 $($row.Name) 的唯一数据目录" }
        $arg = $dirs[0]
        $path = $arg.Groups[1].Value + $arg.Groups[2].Value
        if (-not [IO.Path]::IsPathRooted($path)) { Fail "无法核验服务 $($row.Name) 的数据目录" }
        $sameData = [IO.Path]::GetFullPath($path).TrimEnd('\') -eq $wanted
        $binary = [IO.Path]::GetFullPath($exe.Groups[1].Value)
        $sameBin = ($binary -replace '\.exe$', '') -eq ($program -replace '\.exe$', '')
        if ($row.Name -ne $name) {
            if ($sameData -or $sameBin) { Fail "服务 $($row.Name) 使用相同目录，请核对 -ServiceName 和路径" }
            continue
        }
        if (-not $sameData -or -not $sameBin -or
            ($row.StartName -replace '\s', '') -ne ($account -replace '\s', '')) {
            Fail "服务 $name 的数据目录、程序路径或账户不匹配，拒绝操作"
        }
        $found = $row
    }
    return $found
}

function Assert-PgBinaryRoot([string]$root) {
    if (-not (Test-Path -LiteralPath $root)) { return }
    $item = Get-Item -LiteralPath $root -Force
    $stamp = Join-Path $root '.evowiki-source'
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        -not (Test-Path -LiteralPath $stamp -PathType Leaf) -or
        [IO.File]::ReadAllText($stamp).Trim() -notmatch '^[a-f0-9]{64}(,[a-f0-9]{64}){2}$' -or
        -not (Test-Path -LiteralPath (Join-Path $root 'bin\pg_ctl.exe') -PathType Leaf)) {
        Fail "无法确认 $root 是安装器创建的 PostgreSQL 程序目录，拒绝覆盖或删除"
    }
    # Do not descend into junctions. A valid install stamp does not authorize deleting a nested vault.
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($item.FullName)
    while ($pending.Count) {
        foreach ($entry in (Get-ChildItem -LiteralPath $pending.Pop() -Force -ErrorAction Stop)) {
            if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                $entry.Name -in '.obsidian', '.git', 'PG_VERSION', '.env', '.evowiki-owner.json') {
                Fail "程序目录内发现链接或受保护数据 $($entry.FullName)，拒绝覆盖或删除"
            }
            if ($entry.PSIsContainer) { $pending.Push($entry.FullName) }
        }
    }
}
