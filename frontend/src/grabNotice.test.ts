import { describe, expect, it } from "vitest";

import { grabNotice } from "./grabNotice";

describe("grabNotice", () => {
  it("names the client that took the release", () => {
    expect(grabNotice("Jumbo Comics 098", { protocol: "http" })).toBe("Download of Jumbo Comics 098 started.");
    expect(grabNotice("Example v01", { protocol: "usenet" })).toBe("Example v01 sent to SABnzbd.");
    expect(grabNotice("Example v01", { protocol: "torrent" })).toBe("Example v01 added to qBittorrent.");
    expect(grabNotice("Example v01", {})).toBe("Example v01 added to qBittorrent.");
  });
});
