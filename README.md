# liangyou09 的 Codex 创作技能

**简体中文** | [English](README.en.md)

这三个技能可以独立安装。按你手头的素材选择，安装后，把表里的示例发给 Codex 即可开始。

| 技能 | 适合什么时候用 | 调用示例 |
| --- | --- | --- |
| [小说拆段与关键图](novel-to-keyframes/SKILL.md) | 手头有小说或分镜，想把一场戏拆成镜头，选出要画的关键帧，并让人物动作、道具和视线接得上。 | `$novel-to-keyframes 把这段小说拆成分镜，标出哪些镜头需要首尾帧，并写出对应的出图提示词。` |
| [短视频导演与精剪](short-video-director/SKILL.md) | 想把点子拍成短片、把零散素材剪成片，或按时间码找出粗剪里跳切、动作重复和节奏拖沓的位置。 | `$short-video-director 看这版粗剪的 00:08–00:11，找出递杯动作重复的帧，给我一版接得上的剪法。` |
| [Live2D 角色制作](live2d-production/SKILL.md) | 从单张立绘或分层 PSD 开始做 Cubism 模型，也可以接手已有模型，排查转头时的拉伸、重影或接缝。 | `$live2d-production 检查这份分层 PSD，列出做左右转头前需要拆开和补画的部位。` |

## 在 Codex 里安装

把下面这段发给 Codex。只需要其中一个技能时，保留对应的目录名即可。

```text
$skill-installer 请从 https://github.com/liangyou09/skills 的 main 分支安装以下三个技能目录：
novel-to-keyframes
short-video-director
live2d-production
```

安装完成后，在下一条消息里输入 `$技能名` 并说明任务。实际生成图片、剪辑视频或导出 Cubism 模型时，还需要当前环境具备相应的图像、视频或建模工具。

## 在 Windows 上用 Git 管理安装

如果想自己改技能，或希望用 `git pull` 更新，可以让 Codex 通过目录联接直接读取本地仓库。先在准备长期存放仓库的位置打开 PowerShell 并克隆。如果已经克隆过，直接进入已有仓库的根目录，执行第二段命令。

```powershell
git clone https://github.com/liangyou09/skills.git
Set-Location -LiteralPath .\skills
```

在仓库根目录为三个技能分别建立联接。已有同名安装会提示并跳过。

```powershell
$repo = (Get-Location).Path
$codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skillsDir = Join-Path $codexDir 'skills'
New-Item -ItemType Directory -Path $skillsDir -Force | Out-Null

foreach ($name in 'novel-to-keyframes', 'short-video-director', 'live2d-production') {
    $source = Join-Path $repo $name
    $entry = Join-Path $source 'SKILL.md'
    if (!(Test-Path -LiteralPath $entry -PathType Leaf)) {
        throw "找不到 $entry，请从仓库根目录运行。"
    }
    $link = Join-Path $skillsDir $name
    if (Test-Path -LiteralPath $link) {
        Write-Host "已存在，跳过 $link"
        continue
    }
    New-Item -ItemType Junction -Path $link -Target $source -ErrorAction Stop | Out-Null
}
```

保留本地仓库的位置。以后在仓库根目录运行 `git pull --ff-only` 即可更新已联接的技能。
