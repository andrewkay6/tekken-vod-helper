import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

afterEach(() => {
  cleanup();
  // The shell owns the address bar through the History API, so a test that navigated
  // has to leave it back where a browser reload would put it.
  window.history.replaceState(null, "", "/");
});
