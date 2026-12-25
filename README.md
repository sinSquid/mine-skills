# mine-skills

个人维护的 Agent Skills。每个 Skill 在 `skills/` 下有自己的目录和一份 `SKILL.md`。

## 技能索引

- [codex-cli-runner](skills/codex-cli-runner/SKILL.md) 主对话和侧边对话默认将任务转发给 Codex CLI，由 CLI 执行并生成答复。`cc` 可显式指定 CLI。
- [git-test-release](skills/git-test-release/SKILL.md) 用于测试发布中的 Git 操作，包括合入测试分支和推送测试 Tag。
- [prompt-optimizer](skills/prompt-optimizer/SKILL.md) 把口语、零散需求或已有提示词整理成可直接交给 AI 的指令。

## 新建 Skill

在仓库根目录复制[模板](template/skill-template/SKILL.md)，把 `my-skill` 换成实际名称。

```sh
cp -R template/skill-template skills/my-skill
```

把 `SKILL.md` 的 `name` 改成目录名，用 `description` 说明技能能做什么、什么时候使用。按实际流程填写正文，删掉模板提示和用不到的小节。

按需在技能目录里加 `scripts/`（执行脚本）、`references/`（参考资料）或 `assets/`（模板、图片等素材）。在 `SKILL.md` 里用相对路径引用，并说明什么时候读取或使用。

## 在 Codex 中使用

在仓库根目录运行下面的命令，把 `my-skill` 换成要启用的技能名。之后直接编辑仓库里的文件即可。

```sh
mkdir -p "$HOME/.agents/skills"
ln -s "$PWD/skills/my-skill" "$HOME/.agents/skills/"
```
