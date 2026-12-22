/** The roster this window falls back to when a project has never named a character.

  `ProjectState.characters` is learned, not configured: packet 08 grows it from the rows an
  operator edits, so a project that has just been opened with no matches answers with an empty
  list. The legacy desktop application has always covered that by loading the bundled
  `tekken_vod_helper/characters.txt` (`VodMode._load_default_characters`), and `#character` in
  `prototypes/desktop-mockups/mockups.html` is drawn against exactly that list — its count reads
  `2 of 43`, and the file holds 43 names.

  A browser cannot read a file out of the Python package and nothing here may reach a network, so
  the same names are carried as a compiled constant, in the file's own sorted order. It is a
  fallback and never a filter: a project that has learned a name the roster does not hold still
  offers it, because that roster is what `state.characters` answers with whenever it is not empty.
*/

export const DEFAULT_CHARACTERS: readonly string[] = [
  "Alisa",
  "Anna",
  "Armor King",
  "Asuka",
  "Azucena",
  "Bob",
  "Bryan",
  "Claudio",
  "Clive",
  "Devil Jin",
  "Dragunov",
  "Eddy",
  "Fahkumram",
  "Feng",
  "Heihachi",
  "Hwoarang",
  "Jack-8",
  "Jin",
  "Jun",
  "Kazuya",
  "King",
  "Kuma",
  "Kunimitsu",
  "Lars",
  "Law",
  "Lee",
  "Leo",
  "Leroy",
  "Lidia",
  "Lili",
  "Miary Zo",
  "Nina",
  "Panda",
  "Paul",
  "Raven",
  "Reina",
  "ROGER Jr.",
  "Shaheen",
  "Steve",
  "Victor",
  "Xiaoyu",
  "Yoshimitsu",
  "Zafina",
];
