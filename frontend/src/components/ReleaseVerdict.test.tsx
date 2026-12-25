import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ReleaseVerdict } from "./ReleaseVerdict";

afterEach(cleanup);

it("says why an automatic search would not take a release", () => {
  const { container } = render(
    <ReleaseVerdict decision={{ accepted: false, reasons: ["no seeders"] }} />,
  );
  expect(container.textContent).toBe("Rejected automatically: no seeders");
});

it("says so when it would, and stays silent without a decision", () => {
  const { container, rerender } = render(
    <ReleaseVerdict decision={{ accepted: true, reasons: ["matches volume 3"] }} />,
  );
  expect(container.textContent).toBe("Accepted automatically: matches volume 3");
  rerender(<ReleaseVerdict />);
  expect(container.textContent).toBe("");
});
