---
description: Agente sintético de fixture.
mode: subagent
hidden: true
permissions:
  - {action: "*", resource: "*", effect: deny}
  - {action: read, resource: "*", effect: allow}
  - {action: glob, resource: "*", effect: allow}
  - {action: grep, resource: "*", effect: allow}
  - {action: edit, resource: "*", effect: allow}
  - {action: shell, resource: "*", effect: allow}
  - {action: read, resource: "*.env", effect: deny}
  - {action: read, resource: "*.env.*", effect: deny}
  - {action: read, resource: "*.env.example", effect: allow}
  - {action: edit, resource: "*.opencode/*", effect: deny}
  - {action: external_directory, resource: "*", effect: deny}
  - {action: shell, resource: "git push*", effect: deny}
  - {action: shell, resource: "git pull*", effect: deny}
  - {action: shell, resource: "git fetch*", effect: deny}
  - {action: shell, resource: "git rebase*", effect: deny}
  - {action: shell, resource: "git switch*", effect: deny}
  - {action: shell, resource: "git worktree*", effect: deny}
  - {action: shell, resource: "git stash*", effect: deny}
  - {action: shell, resource: "git clean*", effect: deny}
  - {action: shell, resource: "git reset --hard*", effect: deny}
  - {action: shell, resource: "git branch -D*", effect: deny}
  - {action: shell, resource: "git checkout -b*", effect: deny}
  - {action: shell, resource: "git checkout main*", effect: deny}
  - {action: shell, resource: "gh *", effect: deny}
  - {action: shell, resource: "curl *", effect: deny}
  - {action: shell, resource: "wget *", effect: deny}
  - {action: shell, resource: "ssh *", effect: deny}
  - {action: shell, resource: "scp *", effect: deny}
---
Fixture sintética: o runner usa apenas o frontmatter de permissões.
