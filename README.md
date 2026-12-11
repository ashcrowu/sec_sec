# Seç, seç!

Seç, seç! is a free Blender add-on for selecting rig controllers by hierarchy or custom rules. Its optional controller zoom makes crowded rigs easier to work with.

## Install

1. Open **Releases** and download the `sec_sec_v*.zip` add-on under **Assets**.
2. In Blender, open **Edit → Preferences → Add-ons**. Choose **Install from Disk** from the top-right menu, select the ZIP, and enable **Seç, seç!**.
3. Enter Pose Mode and open **Seç, seç!** in the 3D Viewport sidebar (`N`).

## Quick start

### 1. Assign a shortcut

Open **Preferences → Keymap**. Set the search filter to **Name**, search for **Sec, sec!**, and assign a key to the entry under **Pose**.

![Finding the Sec, sec! command in the Pose keymap and assigning a shortcut](gifs/1.gif)

### 2. Select by hierarchy

Select a controller, then tap the shortcut or click **Seç, seç!** in the sidebar to select its downstream controls.

![Selecting downstream rig controllers from a selected controller](gifs/2.gif)

### 3. Create a custom rule

Click **+** to add a rule. Select the controls that should activate the rule and click **Trigger**. Select the controls the rule should select and click **Target**. Tap the shortcut with one of the triggers selected to use the rule.

![Creating a custom rule and assigning its Trigger and Target controllers](gifs/3.gif)

Use the folder and export icons next to **JSON** to import or export rules.

### 4. Zoom in on crowded controllers

In **Zoom**, enable **Activate Zoom**. Hold the shortcut and move the pointer to spread out nearby controllers. Right-click to pin the zoom while you select and pose the rig. Release the shortcut and hold it again to exit the pinned view.

![Using controller zoom and pinning it with a right-click to select controls and pose the rig](gifs/4.gif)

## License

Copyright © 2025 Ahmet Koca. This add-on is licensed under the GNU General Public License, version 3 or any later version (`GPL-3.0-or-later`). [Full license text](LICENSE)

Contact [Ahmet Koca](mailto:ahmetk7421@gmail.com).
