# Native draw.io XML

Use UTF-8 and plain XML for authored diagrams. The following single page has two vertices and one editable connector.

```xml
<mxGraphModel adaptiveColors="auto">
  <root>
    <mxCell id="0"/>
    <mxCell id="1" parent="0"/>
    <mxCell id="request" value="Request" vertex="1" parent="1"
      style="rounded=1;whiteSpace=wrap;html=1;fillColor=#EEF4FF;strokeColor=#9DB8F2;">
      <mxGeometry x="40" y="40" width="140" height="60" as="geometry"/>
    </mxCell>
    <mxCell id="valid" value="Valid?" vertex="1" parent="1"
      style="rhombus;whiteSpace=wrap;html=1;fillColor=#FFF6E0;strokeColor=#E8C36A;">
      <mxGeometry x="220" y="30" width="140" height="80" as="geometry"/>
    </mxCell>
    <mxCell id="check" edge="1" parent="1" source="request" target="valid"
      style="edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;endArrow=block;defaultLabelBackgroundColor=page;">
      <mxGeometry relative="1" as="geometry"/>
    </mxCell>
  </root>
</mxGraphModel>
```

## Model and relationships

- For multiple pages, wrap each complete model in `<diagram id="page1" name="Overview">…</diagram>` under one `<mxfile>`. Keep page IDs unique. Cell IDs are unique within a page.
- Cell `0` is the root. Cell `1` is the default layer under `0`. Additional layers are siblings of `1` with their own IDs and optional `value` names. Put normal shapes on a layer or in a container.
- A vertex needs `vertex="1"` and a geometry with positive width and height. Use the [layout guide](layout.md) for spacing. Start with `rounded=1` for actions, `rhombus` for questions, `ellipse` for endpoints and `shape=cylinder3` for stores.
- A titled container uses `swimlane;startSize=24;`. An invisible group uses `group;`. Set each child's parent to the container ID. Child coordinates are relative to its top left. Reserve the title area when positioning children.
- Give each edge its own ID and a child `mxGeometry` with `relative="1" as="geometry"`. Set `source` and `target` to node IDs. Place the edge in the deepest container shared by both endpoints. For two branches of different top-level containers, use their common layer. Incorrect parent coordinates can displace connectors during layout.
- For metadata, wrap a cell in `<UserObject id="api" label="%service%" service="API" placeholders="1">…</UserObject>`. Put the ID on the wrapper once and reference that ID from connectors. Preserve existing wrappers, links, tags, layers and geometry when editing.

## Labels and icons

Use `whiteSpace=wrap;html=1;` for wrapped HTML labels. Encode `&`, `<`, `>` and attribute delimiters as `&amp;`, `&lt;`, `&gt;`, `&quot;` or `&apos;`. A formatted label could be `value="&lt;b&gt;R&amp;amp;D&lt;/b&gt;&lt;br&gt;Lab"`. The HTML and XML layers each interpret entities. Use `&lt;br&gt;` for HTML line breaks. Omit XML comments.

For cloud and brand icons, batch queries with the library prefix when known.

```text
node scripts/find-shapes.js "aws4 lambda" "azure2 storage" "cisco19 router"
```

Each result lists a title, dimensions and style. Copy the full style, escaping it for XML. Retain the aspect ratio. Check that external images appear in the final export. The search accesses the stencil index and may send terms to the icon service. Use a plain labeled box for offline work.

## What the helper checks

`validate` checks the authored subset above, including tag nesting, attribute quoting and entities, root cells, unique cell IDs, parent chains, referenced endpoints and edge geometry. It can inspect raw models and multi-page files with raw or compressed models. It does not check visual placement, every XML feature or the complete draw.io schema. Use Desktop for files with custom layer IDs, comments, CDATA or other unsupported constructs.

`repair` removes surrounding prose or fences, escapes stray ampersands and raw opening angle brackets in quoted attributes, and resets a self-parented layer `1` to parent `0`. It leaves compressed page contents intact. Correct ambiguous documents, missing cells and broken references by hand. Preserve a copy before modifying a user-supplied original.

Optional upstream details for unusual models are in [XML essentials](https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-essentials.md) and the [full XML reference](https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md).
