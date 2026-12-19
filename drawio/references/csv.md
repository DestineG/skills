# CSV import and row mapping

Use CSV when rows describe repeated shapes and relationships, such as teams, services or reporting lines. Keep the original data unchanged. In the draw.io editor, choose **Arrange → Insert → Advanced → CSV**. Replace the example with the configuration and rows together, import and save the result as a `.drawio` file.

```text
# label: %name%
# style: rounded=1;whiteSpace=wrap;html=1;fillColor=%fill%;strokeColor=#617489;
# identity: id
# namespace: team-
# connect: {"from":"manager","to":"id","invert":true,"style":"edgeStyle=orthogonalEdgeStyle;endArrow=block;"}
# width: 160
# height: 60
# nodespacing: 40
# levelspacing: 80
# layout: auto
id,name,manager,fill
lead,"Lead, Platform",,#E7F6EC
build,Build,lead,#EEF4FF
deploy,Deployment,lead,#EEF4FF
```

- Lines beginning with `#` configure the importer. The first data line names the columns. Use exact header names inside `%…%` placeholders. Keep the `connect` object valid JSON on one line.
- Use stable unique keys. The example matches each row's `manager` value to a row's `id`. `invert` makes the lead point to the reports. Empty manager fields mark roots. Expect three vertices and two arrows from Lead.
- Quote fields containing commas. Double literal quotes inside quoted fields. Check duplicate keys, missing references and unintended cycles before importing. For updates, keep the same identity column and namespace and inspect the result on a copy.
- If a local artifact is required without the editor, read the data with a CSV-aware parser. Map each row to an [XML vertex](xml.md) with a prefixed ID such as `team-build`. Make a second pass for edges after all IDs are known. Escape text for the destination label format. Validate and inspect the resulting source. The XML and Mermaid helpers do not import CSV directly.

Optional fallback for advanced directives is the [draw.io CSV import manual](https://www.drawio.com/docs/manual/insert/insert-from-csv/).
