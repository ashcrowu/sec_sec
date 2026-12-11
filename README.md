# Seç, seç!

Seç, seç! is a free Blender add-on for selecting rig controllers by hierarchy or custom rules. Its optional controller zoom makes crowded rigs easier to work with.

## Blender compatibility

Tested and expected to work with Blender 3.5 – 5.3

## Install

1. Open **Releases** and download the `sec_sec_v*.zip` add-on under **Assets**.
2. In Blender, open **Edit → Preferences → Add-ons**. Choose **Install from Disk** from the top-right menu (or **Install…** in older versions), select the ZIP, and enable **Seç, seç!**.
3. Enter Pose Mode and open **Seç, seç!** in the 3D Viewport sidebar (`N`).

## Quick start

### 1. Give it a shortcut

Open **Preferences → Keymap**, set the search filter to **Name**, and search for **Sec, sec!**. Yes, the comma is part of the name. Assign a key to the **Pose** entry.

![Finding the Sec, sec! command in the Pose keymap and assigning a shortcut](gifs/1.gif)

### 2. Select one controller and its descendants

Select a controller and tap your shortcut. Its downstream controls join the selection. Already forgot the shortcut? Click **Seç, seç!** in the sidebar.

![Selecting downstream rig controllers from a selected controller](gifs/2.gif)

### 3. Make a rule for your usual selection

Keep selecting the same controls together? Click **+** to add a rule. Select the controls that should start it and click **Trigger**. Then select the controls you want it to pick and click **Target**. Select any trigger and tap the shortcut to try it.

![Creating a custom rule and assigning its Trigger and Target controllers](gifs/3.gif)

Use the folder and export icons next to **JSON** to import or export rules.

### 4. Pick the controller you actually meant

Open **Zoom** and check **Activate Zoom**. Hold your shortcut and move the pointer to spread nearby controls apart. Right-click to pin the zoom, then select and pose the rig. To exit, release the shortcut and hold it again.

![Using controller zoom and pinning it with a right-click to select controls and pose the rig](gifs/4.gif)

The GIFs feature Victoria Rig (CC) Blender Foundation, published by Demeter Dzadik and posed for the recordings. [Rig](https://studio.blender.org/characters/victoria/v1/) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

## License

Copyright © 2025 Ahmet Koca. This add-on is licensed under the GNU General Public License, version 3 or any later version (`GPL-3.0-or-later`). [Full license text](LICENSE)

Contact [Ahmet Koca](mailto:ahmetk7421@gmail.com).
