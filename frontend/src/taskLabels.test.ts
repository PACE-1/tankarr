import { afterEach, expect, it } from "vitest";
import { ApiError } from "./api";
import { activate, type Catalog } from "./i18n";
import italian from "./i18n/locales/it.json";
import { scheduleLabel } from "./taskLabels";

afterEach(async () => { await activate("en"); });

const label = (interval_seconds: number | null, schedule = "Manual") => scheduleLabel({ interval_seconds, schedule });

it("names an interval like the server does", () => {
  expect([86400, 172800, 3600, 21600, 60, 900, 90].map((seconds) => label(seconds))).toEqual([
    "Every day", "Every 2 days", "Every hour", "Every 6 hours", "Every minute", "Every 15 minutes", "Every 90 seconds",
  ]);
  expect(label(null)).toBe("Manual");
  expect(label(null, "Something new")).toBe("Something new");
});

it("names intervals and fixed times in Italian", async () => {
  await activate("it", italian as Catalog);
  expect([86400, 3600, 1800, 10].map((seconds) => label(seconds))).toEqual(["Ogni giorno", "Ogni ora", "Ogni 30 minuti", "Ogni 10 secondi"]);
  expect(label(null, "Every night between 03:00 and 06:00")).toBe("Ogni notte tra le 03:00 e le 06:00");
});

it("shows a refusal of the server without the name of the error class", () => {
  expect(String(new ApiError("Another user has this name", 409))).toBe("Another user has this name");
});
