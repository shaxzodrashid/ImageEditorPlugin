# PSD layer inspection v1

`export_psd` includes a portable inspection bundle by default. Set
`include_layer_inspection: false` when a delivery needs only the PSD. The
tool exposes the capability in its input schema and reports its result in
`outputs.layer_inspection`. A `ready` result includes the revision ID,
workspace-relative artifact paths and MCP resource URIs. If inspection fails,
the export remains usable and the tool reports `unavailable`.

## Reading an export in another harness

The host can call MCP `resources/read` with the returned `manifest`, `preview`
and `pick-map` resource URIs. The resources carry binary bytes encoded in MCP's
normal blob response. A host with filesystem access can read the same files
directly. Transporting the PSD together with its companion directory preserves
the inspection bundle.

For `poster.psd`, the companion is `poster.psd.layers/`. Read
`current.json` to find the current `revision_id`. The revision directory holds
`manifest.json`, `preview.png`, and `pick-map.u16.gz`. A revision ID is the
lowercase SHA-256 of the exact manifest bytes. Verify that ID, the asset
hashes, and the `psd_sha256` before treating a current bundle as ready. An
explicit historical revision uses the saved revision ID and may remain
available after a newer PSD export has been published at the same path.

The [manifest schema](../schemas/layer-inspection.schema.json) describes v1.
The preview is an sRGB PNG from the export's source snapshot. The map inflates
to exactly `width × height × 2` bytes. A reader can verify both the gzip and
inflated SHA-256 hashes. The bounds are a layer's projected coverage
`[x, y, width, height]` before occlusion. Map pixels describe its visible
footprint. Decode them as row-major unsigned 16-bit little-endian integers.
A zero pixel has no target. A positive value identifies a manifest ordinal.

Convert a pointer into preview-pixel coordinates before looking up one value.
Back-to-front picking uses effective layer alpha above 16 out of 255. Interior
holes expose the layer underneath. Generated background and safe-zone guides
have no ordinals. The manifest contains only layers represented in the map.
The longest preview edge is 1,536 pixels.

## Sending a note

An independent harness owns its draft and sending behavior. When the user
sends, use `type: "psd_layer_ref"` with the exact inspection `revision_id`,
`document_id`, `source_revision`, `layer_id` and user-authored `note`. The
export ID, PSD digest, file reference and display name can aid review. Resolve
the layer ID against the verified original manifest. Treat names as display
data. Ordinals, layer names and pixel coordinates can all change across exports.

Before an explicitly requested edit, use `project_inspect` to verify the live
Image Editor project ID, stable layer ID and revision. A changed or missing
target calls for a fresh review. Each mutation still uses its own current
`expected_revision` and the harness's normal approvals.

This contract covers Image Editor exports with source coverage. A standalone
PSD, including earlier exports without a companion, can still be opened in a
PSD reader. Inspection and annotation require the producer's bundle.
