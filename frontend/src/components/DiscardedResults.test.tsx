import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DiscardedResults } from "./DiscardedResults";

afterEach(cleanup);

it("counts what was left out, most frequent reason first", () => {
  const { container } = render(
    <DiscardedResults discarded={{ "not in English": 1, "over the result limit": 4, "duplicate of another result": 0 }} />,
  );
  expect(container.textContent).toBe("5 results left out: 4 over the result limit, 1 not in English");
});

it("stays silent when nothing was left out", () => {
  const { container } = render(<DiscardedResults discarded={{}} />);
  expect(container.textContent).toBe("");
});
