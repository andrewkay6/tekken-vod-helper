import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { App } from "./App";
import { ApiClient } from "./api/client";
import { HttpBracketApi } from "./features/bracket/api";
import { HttpDetectionApi } from "./features/detection/api";
import { HttpEditorApi } from "./features/editor/api";
import { HttpExportApi } from "./features/export/api";
import { HttpLiveApi } from "./features/live/api";
import { HttpUploadsApi } from "./features/uploads/api";
import { HttpWindowsApi } from "./features/windows/api";
import "./theme.css";
import "./styles.css";

const root = document.getElementById("root");
if (!root) {
  throw new Error("index.html is missing its #root element.");
}

// One client, so one session and one CSRF token: every screen's writes and the shell's reads
// are the same conversation with the same process.
const client = new ApiClient();

createRoot(root).render(
  <StrictMode>
    <App
      client={client}
      editorApi={new HttpEditorApi(client)}
      liveApi={new HttpLiveApi(client)}
      bracketApi={new HttpBracketApi(client)}
      detectionApi={new HttpDetectionApi(client)}
      exportApi={new HttpExportApi(client)}
      windowsApi={new HttpWindowsApi(client)}
      uploadsApi={new HttpUploadsApi(client)}
    />
  </StrictMode>,
);
