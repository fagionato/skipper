---
description: Agente sintético de fixture.
mode: subagent
hidden: true
permissions:
  - {action: "*", resource: "*", effect: deny}
  - {action: read, resource: "*", effect: allow}
  - {action: glob, resource: "*", effect: allow}
  - {action: grep, resource: "*", effect: allow}
  - {action: shell, resource: "git diff*", effect: allow}
  - {action: shell, resource: "git status*", effect: allow}
  - {action: shell, resource: "git log*", effect: allow}
  - {action: shell, resource: "git show*", effect: allow}
  - {action: shell, resource: "git rev-parse*", effect: allow}
  - {action: read, resource: "*.env", effect: deny}
  - {action: read, resource: "*.env.*", effect: deny}
  - {action: read, resource: "*.env.example", effect: allow}
---
Fixture sintética: o runner usa apenas o frontmatter de permissões.
