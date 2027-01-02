# RTW 1.0 reference data

Historical reference for the original game. The collection combines seven Google documents or spreadsheets and five PDF guides supplied as 2022 materials, plus two early-release guides used to corroborate individual troop entries. Use the source ID and location on each row to assess its evidence. Test 5 mechanics and live troop availability require their own verification.

| File | Content | Rows |
| --- | --- | ---: |
| [sources.csv](sources.csv) | Source index, credits, URLs and snapshot checksums where available | 14 |
| [troops.csv](troops.csv) | Historical tier, unlock context and command counts | 85 |
| [troop-evidence.csv](troop-evidence.csv) | Source labels, direct counts and model inputs | 112 |
| [gear-stats.csv](gear-stats.csv) | Historical equipment stats by item, slot and strengthening rank | 3,030 |
| [gear-effects.csv](gear-effects.csv) | Effect names, target and condition labels, and reported numeric sequences | 1,412 |
| [forge.csv](forge.csv) | Strengthening and refinement material counts by rank | 20 |
| [skill-scaling.csv](skill-scaling.csv) | Model coefficients and contributor data-health labels | 114 |
| [defence-model.csv](defence-model.csv) | Contributor physical-defence curves and scenario values | 8,375 |
| [battle-model.csv](battle-model.csv) | Contributor command scaling and effective-unit entries | 81 |
| [guide-notes.csv](guide-notes.csv) | Paraphrased findings with document or page references | 13 |

## Reading the data

- **Troop capacity** records use historical units per full command and their exact reciprocal. The `Count evidence` column distinguishes explicit counts from values derived by dividing model HP per command by HP per individual. The historic Barracks example reports that 101 Guardians occupy two command slots. Verify current stack rounding and selected commander capacity separately.
- **Name resolution** combines identified English singular and plural variants. Unresolved Evil Unit Stats labels remain identifiable as model labels. The model entry `Wargs` and the non-recruitable `Warg` guide entry are independent.
- **Blank values** indicate an unknown or unrecorded field. A tier or unlock condition shown here applies to its source's version and context.
- **Equipment values** retain source slot names, separate silver and gold stars, and retain unequal observations. The effect table gives the source's numeric sequence and bracketed qualifiers. Consult the linked source cell for the full effect and how each amount applies.
- **Player models** preserve fitted coefficients and source data-health assessments. The defence export uses readable numeric values from the first four defence sheets. Three additional commander sheets in the source contain broken references and are indexed through the source document.

The public archive contains factual extracts and original summaries. The source index links to Google originals and identifies supplied PDFs by filename, page count and SHA-256. Keep the version and source columns attached when importing these records into another catalog.
