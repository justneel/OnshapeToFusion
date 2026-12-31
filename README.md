# OnshapeLink for Fusion

**Design in Onshape, machine in Fusion.** OnshapeLink is an Autodesk Fusion add-in that brings Onshape parts into a Fusion design and updates them in place when the model changes. Your Manufacture setups stay, and toolpath selections are re-linked to the new geometry.

![Two Onshape parts linked into a Fusion design, with the ONSHAPE panel at the right of the toolbar](docs/images/linked-parts.png)

## Why

When you re-import a changed model, toolpaths lose the edges and faces they were built on. OnshapeLink replaces the geometry inside the existing Fusion bodies, then uses Onshape's own entity IDs to find each selected edge, face and vertex again.

## Features

- **Browse Onshape from Fusion.** See the documents you changed in the last 30 days, or search your 500 most recently changed ones.
- **Pick only what you need.** Link single parts or a whole Part Studio. One design can link parts from several documents.
- **Update with one click.** Changed parts are swapped in place, and renamed parts are renamed in Fusion. Parts that are the same as before are left alone.
- **Keep your CAM work.** Contour, face and hole selections are re-linked with their settings, and open contours keep their direction so the tool stays on the same side.
- **Avoid cutting the wrong place.** A selection that can't be re-linked is emptied and listed for you to re-pick.
- **Regenerate automatically.** Out-of-date toolpaths regenerate after an update.
- **Keep working while it loads.** Onshape requests run in the background.
- **Unlink any part.** It stays in your design, but updates no longer change it.
- **Links are saved in the design**, so they still work after you close and reopen it.

## Screenshots

| 1. Choose a document | 2. Tick the parts to link |
| --- | --- |
| ![Document picker listing recently changed Onshape documents](docs/images/choose-document.png) | ![Part picker with two parts ticked and a Link 2 parts button](docs/images/choose-parts.png) |

## Install

You need Autodesk Fusion on macOS or Windows, and an Onshape account.

1. Download or clone this repository.
2. In Fusion, go to **Utilities > Add-ins > Scripts and Add-ins > Add-ins**, click **+**, and choose the `OnshapeLink` folder.
3. Click **Run**, and tick **Run on Startup** to load it every time.

An **ONSHAPE** panel appears on the Design workspace's Solid tab and on every Manufacture tab.

### Add your Onshape API keys

1. Create a key with **Read** permission at <https://dev-portal.onshape.com/keys>.
2. In Fusion, open the **ONSHAPE** panel's dropdown and click **Onshape API Keys**.
3. Paste the access key and secret key, and click **Save**.

The add-in sends the keys only to `onshape.com` servers. It checks them with Onshape, then stores them unencrypted in `~/.onshape_fusion/config.json`. On macOS, only your user account can read that file.

## Use

1. Open a parametric Fusion design and click **Link Onshape Parts**.
2. Pick a document, click **Next**, tick the parts, and click **Link**.
3. Create your setups and toolpaths in the Manufacture workspace.
4. After you change the model in Onshape, click **Update from Onshape**.
5. Read the summary, and re-pick any selections it lists. Toolpaths regenerate when you close it.

To stop updating a part, open the **ONSHAPE** panel's dropdown, click **Unlink Onshape Parts** and tick it. To link it again, use **Link Onshape Parts**, which adds a new copy.

Always check regenerated toolpaths before you machine.

## How it works

1. **Export:** each part is exported from Onshape as ACIS (`.sat`), along with its topology and stable entity IDs.
2. **Import:** the geometry becomes a Base Feature. Each part gets its own component, except in Fusion Part designs, which allow only one.
3. **Update:** the new geometry is swapped into the existing bodies.
4. **Re-link:** each CAM selection is matched by its Onshape ID. Entities without an ID are matched by geometry, to within 0.01 mm.

To change the matching method, set `"cam_match"` in `~/.onshape_fusion/config.json`:

| Value | Behavior |
| --- | --- |
| `"onshape_id"` | Match by Onshape entity ID (default) |
| `"geometry"` | Match only geometry that hasn't changed |
| `"off"` | Don't re-link. Selections can end up on the wrong geometry |

## Limitations

- Re-linking by Onshape ID is a prototype. An edge or face that no longer exists in Onshape has to be re-picked.
- Only toolpath selections are re-linked. When a part's geometry changes, timeline features that refer to its faces or edges, such as an Align or a sketch on a face, lose their references. Move features that act on whole bodies keep working.
- Keeping an open contour's direction relies on a Fusion API that isn't officially supported (`CurveSelection.outputGeometry`).
- Updates always use the latest state of the Onshape workspace, not a version.
- Parts deleted in Onshape are reported and left unchanged in Fusion.
- Deleting features in Onshape can renumber its parts. Updates follow the new IDs, except for parts linked before the add-in saved Onshape IDs: link those again.
- Only solid and surface parts are listed. Meshes, wires, composite parts and flat patterns aren't.
- The picker works with documents on `cad.onshape.com` only.

## Troubleshooting

- **Log file:** `~/.onshape_fusion/onshapelink.log` records each Onshape request, import and re-link attempt.
- **Check your keys outside Fusion:**

  ```bash
  python3 tools/check_onshape.py --docs
  ```

## Development

| Path | Purpose |
| --- | --- |
| [`OnshapeLink/OnshapeLink.py`](OnshapeLink/OnshapeLink.py) | Add-in entry point, commands and toolbar |
| [`OnshapeLink/onshape_client.py`](OnshapeLink/onshape_client.py) | Onshape REST client |
| [`OnshapeLink/onshape_ids.py`](OnshapeLink/onshape_ids.py) | Maps Fusion geometry to Onshape IDs |
| [`OnshapeLink/cam_remap.py`](OnshapeLink/cam_remap.py) | Saves and re-links CAM selections |
| [`OnshapeLink/picker/picker.html`](OnshapeLink/picker/picker.html) | Document and part picker |
| [`tools/check_onshape.py`](tools/check_onshape.py) | Tests API keys and exports |
| [`tools/fusion_dev.py`](tools/fusion_dev.py) | Reloads and drives the add-in from a terminal |

After you edit the code, stop and re-run the add-in in Fusion. To use `fusion_dev.py` instead, set `"dev_channel": true` in `~/.onshape_fusion/config.json` and restart the add-in once. The channel runs any Python code written to its command file, so leave it off when you aren't developing.

## License

Copyright (C) 2026 Neel

OnshapeLink is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It comes with no warranty. See [LICENSE](LICENSE) for the full text.

OnshapeLink isn't affiliated with or endorsed by Onshape, PTC or Autodesk.
