# Mermaid to editable cells

Write UTF-8 `.mmd` text with the type keyword on the first line after any frontmatter or directives. Keep IDs stable and short, such as `job_1`. Avoid reserved IDs like `end` and `class`. Put spaces, punctuation and localized text in quoted flowchart labels. Write one statement per line.

```mermaid
flowchart LR
  receive["Receive job"] --> ready{"Worker free?"}
  ready -->|Yes| run["Run job"]
  ready -->|No| wait["Queue job"]
  wait -.-> ready
  classDef step fill:#EEF4FF,stroke:#9DB8F2,color:#1B1F24
  classDef decision fill:#FFF6E0,stroke:#E8C36A,color:#1B1F24
  class receive,run step
  class ready decision
  style wait fill:#FFF0E5,stroke:#F0B48A,color:#1B1F24
  linkStyle default stroke:#68778B
```

Choose `TD` for top-down, `LR` for left-to-right, `BT` or `RL` for reversed flows. Use `([Start])` for a terminal and `[(Store)]` for storage. Group related steps with `subgraph Name` and `end`. Assign a common `classDef` to repeated roles, `style` for an exception and `linkStyle 0` for the first declared edge. Use hex colors and simple HTML such as `<br>`.

For a crowded flowchart with many branches, feedback loops or endpoints, try this frontmatter before the flowchart header. Let the Mermaid converter do the layout. Skip Desktop's XML `--layout` on the result.

```yaml
---
config:
  layout: elk
---
```

## Other common headers

| Header | Syntax to start with |
| --- | --- |
| `sequenceDiagram` | Declare `participant Q as Queue`. Use `A->>Q: Submit` and `Q-->>A: Accepted`. Close each `alt`, `loop` or `opt` block with `end`. |
| `classDiagram` | `Worker <\|-- BatchWorker` for inheritance, `Worker "1" --> "*" Job` for associations. Put members in braces. |
| `stateDiagram-v2` | `[*] --> Ready` starts a lifecycle. `Ready --> Running : claim` labels a transition. |
| `erDiagram` | `TEAM \|\|--o{ JOB : owns` models one team with zero or more jobs. List attributes as `type name PK` or `type name FK` in entity blocks. |
| `gantt` | Set `dateFormat YYYY-MM-DD`. Give each task a start date or `after taskId` and a duration. |
| `mindmap`, `timeline`, `journey`, `pie`, `gitGraph` | Use indentation for hierarchy, dated events for timelines, task scores for journeys, numeric values for slices and explicit commits for branches. |

## Conversion and fallback

Use the [Desktop conversion workflow](../SKILL.md) when available. Keep the resulting `.drawio`. Use `--mermaid-image 1` only when the user explicitly requests a single static image cell.

For conversion without Desktop, install no packages. Node 18+ runs the downloaded draw.io converter in a local Chrome, Edge or Chromium browser. Set `CHROME_PATH` to the browser executable if discovery fails.

```text
node scripts/mermaid-to-drawio.js jobs.mmd -o jobs.drawio
node scripts/drawio-utils.mjs validate jobs.drawio
```

Exit 1 means conversion failed. Check the keyword, ID syntax and quotes if the diagram is empty. Exit 2 indicates incorrect arguments. Exit 3 means no usable browser or converter. In that case write XML for a local source. For a Mermaid-only browser link, `node scripts/mermaid-to-drawio.js --link jobs.mmd` prints a `#create=` link without producing a local file. For an existing `.drawio` use `drawio-utils.mjs url` instead.

Optional fallback for rarer types and version-specific grammar is the [upstream Mermaid reference](https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/mermaid-reference.md).
