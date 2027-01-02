# Native screen atlas

The recovery graph lives in [navigation.py](navigation.py). The reader uses the current emulator frame to identify a screen and its available navigation control. Each input must produce an allowed, visibly changed parent before recovery continues. Recovery keeps the existing Mobs panel when a feature asks to return to sweeping. When a task asks for the configured settlement, it waits for the overworld and checks the exact settlement coordinates and its owned settlement controls.

| Screen or variant | Visual anchors | Recovery edge |
| --- | --- | --- |
| Neutral world map, owned settlement card, power land, mob, or focused march | Bottom Items, Commander, Fellowship and Mathom menu. The selected object can add Enter/Summon, March or Sweep; named march details have routes and countdowns. | Stop at the map. When an exact home is required, use the recognized castle shortcut or an exact owner label followed by the verified owned settlement card. |
| Search sidebar while the world map is behind it | Mobs or a map resource title in the upper left section. | Use the established map-side dismissal point and verify the sidebar is gone. |
| Mobs panel, with or without results | Search for wandering troops, starting point, level. A result adds the numeric cursor and map focus marker. | Preserve on routine task return. To recover to a named home, dismiss the panel and verify the map before using the home control. |
| Other native search panel | Resource search/starting point text and known map controls. | Dismiss, then verify the map. |
| Choose Army with no row, selected row, or scrolling list | Choose Army heading, Sweep header for a verified sweep, and selected/partial roster rows. | Visible Back to a confirmed map or restored Mobs panel. During a closing animation, wait only for the order footer to disappear. |
| Notification report list or an open mini report | Notification heading, exact result row and optional matching battle detail. | Visible Back to the map or search. A changed report subview may still be inside Notification. |
| Battle casualty chart | Both Total and Overview in their anchored regions. | Close the chart and verify Notification. |
| Settlement interior | Visible Back and either Build/Barracks controls or the exact Main Hall label. | Visible Back to map. |
| Army | Exact Army heading while viewing the settlement roster. | Visible Back to settlement. |
| Outfit | Exact Outfit heading or the named commander and anchored reserve panel. | Visible Back to Army. Recovery never assigns troops. |
| Apothecary with empty, selected treatment draft or active treatment | Exact Apothecary heading; the treatment engine also checks capacity, rows and quote/timer when relevant. | Visible Back to settlement. A glowing or obscured Back requires a fresh observation. |
| Treatment Speed+ | Verified inventory, item labels and treatment countdown. | Close to Apothecary. An unresolved application remains open for its receipt. |
| Barracks | Exact Barracks heading. Queue and stock readers verify individual troop/queue identity separately. | Visible Back to settlement. |
| Conscript, with or without a draft | Exact Conscript heading. Free queue, selected troop, quantity and confirmed price are separate action checks. | Visible Back to Barracks or the exact draft-discard prompt. |
| Conscript draft exit | Tip and exact two-line discard question, aligned Cancel and OK controls. | Discard only an unsubmitted draft with no unresolved application. Verify Barracks afterward. |
| Gold Levy | Exact panel heading when readable. The retained settlement screenshot shows its entry. | Visible Back only if recognized. Levy claims still need native offer and receipt proof. |
| Recall | A fresh named reverse route and observed countdown. Returning cards can have a double chevron. | Remain on the world map. The real speedup picker and application receipt still need live proof. |
| Other confirmation, connection popup, unknown overlay or loading | Exact modal words may block recovery. Unknown views require a recognized Back icon with a changed successor header. | Preserve unresolved actions. Stop if no verified edge, no progress, or a repeated state. Generic OK/Retry never licenses a click. |

With `RTW_NAVIGATION_ATLAS_FIXTURES` pointed at a local evidence directory, the automated replay checks retained world map, settlement, search, army, Apothecary, Conscript and discard captures. Deterministic tests also drive the full guarded discard-to-home route and verify pending and generic modal refusal. The atlas does not ship account screenshots. Battle chart, Outfit, open levy, connection and recall variants should each receive a targeted native transition replay when representative captures exist.
