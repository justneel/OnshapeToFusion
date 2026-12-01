# OnshapeLink for Fusion

Bring Onshape parts into a Fusion design, and update them in place when the model changes, so your Manufacture setups and toolpaths are kept.

## How it works

- **Link Onshape Parts** opens a panel. It lists the Onshape documents you changed in the last 30 days, and the search box searches all of them. Pick a document, click **Next**, and tick parts (or a whole Part Studio).
- Each part is exported from Onshape as ACIS (`.sat`), read straight into Fusion, scaled from Onshape's mm, and added as a Base Feature:
  - **Assembly designs:** one component per part.
  - **Part designs**, which allow only one component: in the root component.
- **Update from Onshape** exports the linked parts again and swaps the new geometry into the existing bodies, so setups keep pointing at them. Before the swap it records each toolpath's selected edges and faces by geometry. After the swap it:
  - reselects the same geometry on the new body (to within 0.01 mm), and keeps each selection's settings,
  - keeps open contours running the same way, so the tool stays on the same side,
  - regenerates out-of-date toolpaths.
- Selections on geometry that actually changed are listed for re-picking. Fusion would otherwise keep them pointing at the wrong geometry, so they are emptied: the operation then shows a "missing selections" warning and makes no toolpath until you re-pick.
- Onshape requests run on a background thread, so Fusion stays responsive.
- Links are saved in the Fusion design, so they still work after you close and reopen it. One design can link parts from several Onshape documents.

## Setup

1. **Install in Fusion:** go to Utilities > Add-ins > Scripts and Add-ins > Add-ins tab, click **+**, choose the `OnshapeLink` folder, then click **Run** (and tick *Run on Startup*).
2. An **ONSHAPE** panel with **Link Onshape Parts** and **Update from Onshape** appears on the Design > Solid tab and on every Manufacture tab.
3. **Onshape API keys:** go to https://dev-portal.onshape.com/keys and create a key with **Read** permission. In Fusion, open the **ONSHAPE** panel's dropdown, click **Onshape API Keys**, and paste the access and secret keys. The add-in checks them with Onshape and saves them in `~/.onshape_fusion/config.json` (readable by your user only). If no keys are set, **Link Onshape Parts** opens this dialog for you.
4. **Check the keys** (optional, outside Fusion):
   ```bash
   python3 tools/check_onshape.py --docs
   ```

## Use

1. In a Fusion design, click **Link Onshape Parts**, pick a document, tick the parts, and click **Link**.
2. Set up CAM as usual.
3. After you change the model in Onshape, click **Update from Onshape**. Read the summary, close it, and the toolpaths regenerate.

## Troubleshooting

- Everything the add-in does is logged to `~/.onshape_fusion/onshapelink.log`: each Onshape request with its duration, each imported body's size, and every CAM selection re-link attempt.
- After you edit the add-in's code, stop and re-run it in Utilities > Add-ins. It reloads its own modules.

## Limits

- Only geometry that is unchanged is re-linked automatically. A contour along an edge that changed (moved, got longer, was split) has to be re-picked.
- Keeping an open contour's direction relies on `CurveSelection.outputGeometry`, which Fusion marks as not officially supported.
- Parts deleted in Onshape are reported and left as they are. Renamed parts are renamed in Fusion.
- It always pulls the latest workspace state of the Onshape document.
- Only solid and surface parts are listed (no meshes, wires, composite parts or flat patterns).
