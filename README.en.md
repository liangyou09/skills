# Creative skills for Codex by liangyou09

[简体中文](README.md) | **English**

Choose a skill based on whether you’re working with fiction, video footage, or character artwork. Each skill can be installed on its own. Try the example prompt with your own material.

| Skill | When to use it | Example prompt |
| --- | --- | --- |
| [Fiction to storyboards and keyframes](novel-to-keyframes/SKILL.md) | Break a scene into shots, choose which keyframes to draw, and keep actions, props, and eyelines consistent across cuts. You can start with prose or an existing storyboard. | `$novel-to-keyframes Turn this passage into a storyboard. Mark the shots that need both a first and a last frame, and write an image prompt for each frame.` |
| [Short film directing and editing](short-video-director/SKILL.md) | Plan a short from an idea, cut footage into a film, or use timecodes to pinpoint jump cuts, repeated actions, and slow spots in a rough cut. | `$short-video-director Watch 00:08–00:11 of this rough cut. Find the frames where the cup handoff repeats and suggest a cut that makes it one continuous action.` |
| [Live2D character production](live2d-production/SKILL.md) | Build a Cubism model from a character illustration or layered PSD, or diagnose stretching, ghosting, and visible seams when an existing model turns its head. | `$live2d-production Inspect this layered PSD. Which parts should I separate, and which hidden areas should I paint in before rigging a left and right head turn?` |

## Install in Codex

Send the following message to Codex. To install just one skill, keep only its directory name in the list.

```text
$skill-installer Install the following skill directories from the main branch of https://github.com/liangyou09/skills
novel-to-keyframes
short-video-director
live2d-production
```

After installation, type the skill name with a `$` prefix in your next message and describe the task. Generating images, editing video, or exporting a Cubism model requires the corresponding tools in your environment.

## Manage the installation with Git on Windows

If you want to edit the skills or update them with `git pull`, use directory junctions so Codex reads directly from your local clone. Open PowerShell in the folder where you want to keep the repository and run the commands below. If you already have a clone, open its root directory and skip to the second block.

```powershell
git clone https://github.com/liangyou09/skills.git
Set-Location -LiteralPath .\skills
```

From the repository root, create a junction for each skill. The script skips any skill whose destination already exists and prints its path.

```powershell
$repo = (Get-Location).Path
$codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skillsDir = Join-Path $codexDir 'skills'
New-Item -ItemType Directory -Path $skillsDir -Force | Out-Null

foreach ($name in 'novel-to-keyframes', 'short-video-director', 'live2d-production') {
    $source = Join-Path $repo $name
    $entry = Join-Path $source 'SKILL.md'
    if (!(Test-Path -LiteralPath $entry -PathType Leaf)) {
        throw "Cannot find $entry. Run this from the repository root."
    }
    $link = Join-Path $skillsDir $name
    if (Test-Path -LiteralPath $link) {
        Write-Host "Already exists, skipping $link"
        continue
    }
    New-Item -ItemType Junction -Path $link -Target $source -ErrorAction Stop | Out-Null
}
```

Keep the clone in the same location. To update the linked skills, run `git pull --ff-only` from the repository root.
