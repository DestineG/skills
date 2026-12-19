# Layout, color and export quality

## Manual placement

Keep the main flow in one direction. A starting grid for ordinary steps is `x = 40 + 180 × column`, `y = 40 + 120 × row`. Use 140 × 60 steps and 140 × 80 decisions, aligning their centers. Expand the grid for long labels, CJK, math or larger icons. Leave a clear gutter between parallel branches.

For horizontal swimlanes, try `swimlane;horizontal=0;startSize=110;` with height 150. Start the first child at (120, 45) in the lane's own frame. Align steps that occur at the same stage across lanes. Keep [container parents](xml.md) correct before adjusting edges.

Prefer `edgeStyle=orthogonalEdgeStyle;rounded=1;` for flows or `entityRelationEdgeStyle` for ER connectors. Start without hard-coded waypoints or entry and exit anchors. Label decision branches with a few words. Reserve dashed lines for one explained meaning. Reroute crossings, especially those that appear to intersect a node.

## Color by role

Use two to four roles from this starting palette. Keep the same treatment for the same meaning, reinforced by shape or text. Use dark text (`#1B1F24`) on pale fills, a 1–1.5 px border and generous internal padding. Avoid heavy shadows. Inspect contrast in the target viewer and in grayscale for print.

| Role | Fill | Stroke |
| --- | --- | --- |
| Step | `#EEF4FF` | `#9DB8F2` |
| Entry or success | `#E7F6EC` | `#8BCB9F` |
| Decision | `#FFF6E0` | `#E8C36A` |
| Wait or retry | `#FFF0E5` | `#F0B48A` |
| Failure | `#FDECEC` | `#EBA3A3` |
| Data | `#F3EEFF` | `#B9A6F0` |
| External service | `#F2F4F7` | `#B8C0CC` |

## Desktop XML layout

Use ELK on authored XML when structure matters more than exact positioning. Supply sensible sizes, approximate positions and correct edge endpoints. Save the laid-out source separately, inspect and export from that copy. Keep both `.drawio` files.

| `--layout` value | Use |
| --- | --- |
| `verticalFlow`, `horizontalFlow` | Layered pipelines from top or left |
| `verticalTree`, `horizontalTree` | Reporting lines and hierarchies |
| `radialTree` | Tree around a central node |
| `organic` | Networks and loosely connected clusters |
| `libavoid` | Reroute edges around fixed vertices. Skip this after a flow or tree preset that already routes edges. |

```powershell
.\scripts\drawio.ps1 -Arguments @('-x','-f','xml','--layout','verticalFlow','-o','jobs-layout.drawio','jobs.drawio')
node scripts/drawio-utils.mjs validate jobs-layout.drawio
```

For native Linux or macOS use `drawio -x -f xml --layout verticalFlow -o jobs-layout.drawio jobs.drawio`. A custom layout replaces the preset with a single JSON array argument. In PowerShell assign the JSON to a single-quoted string and pass the variable as one element of `-Arguments`.

```json
[{"layout":"elkLayered","config":{"elk.direction":"RIGHT","elk.spacing.nodeNode":40,"elk.layered.spacing.nodeNodeBetweenLayers":80,"edgeStyle":"orthogonal","corners":"rounded"}}]
```

Choose `UP`, `DOWN`, `LEFT` or `RIGHT`. Additional algorithms include `elkTree`, `elkRadial`, `elkOrganic`, `elkStress` and `elkBox`. If the build lacks layout support, keep explicit positions.

## Papers and technical blogs

Render a 2× PNG and inspect the image at the intended reading size. Check every label and edge for clipping, overlaps, stray arrows and crossings. Verify alignment, padding, contrast and CJK or math glyphs. Fix the source, repeat the render and verify the result. Keep the editable source with the final export.

```powershell
.\scripts\drawio.ps1 -Arguments @('-x','-f','png','-s','2','-e','-b','10','-o','jobs.drawio.png','jobs.drawio')
.\scripts\drawio.ps1 -Arguments @('-x','-f','pdf','--crop','-e','-b','5','-o','jobs.drawio.pdf','jobs.drawio')
```

For LaTeX use cropped vector PDF or SVG with a 5 px border. For blogs use the checked PNG or SVG with a 10 px border. Check the final format too, since fonts and linked images can render differently. See [platforms and flags](platforms.md) for page selection, dimensions and GPU issues.
