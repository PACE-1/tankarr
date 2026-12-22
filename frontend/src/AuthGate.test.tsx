import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "./api";
import payloads from "./apiPayloads.json";
import AuthGate from "./AuthGate";
import type { AuthStatus } from "./types";

vi.mock("./App", () => ({
  default: ({ authentication }: { authentication: AuthStatus }) =>
    <p>{authentication.configured && authentication.method === "forms" ? "Log out offered" : "No log out"}</p>,
}));
afterEach(cleanup);

it("offers Log out right after signing in and returns to the login page when the session ends", async () => {
  vi.spyOn(api, "authStatus").mockResolvedValue({ configured: true, method: "forms", authenticated: false, username: null, oidc_login_url: "/api/auth/oidc/login" });
  vi.spyOn(api, "login").mockResolvedValue(payloads.login as AuthStatus);
  render(<AuthGate />);
  fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "fixture-user" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "fixture-password" } });
  fireEvent.click(screen.getByRole("button", { name: "Log In" }));
  await screen.findByText("Log out offered");
  act(() => { window.dispatchEvent(new CustomEvent("tankarr:authentication-required")); });
  expect(screen.getByLabelText("Password")).toBeTruthy();
  // The login reply has no OpenID Connect address; the one already known is kept.
  expect(screen.getByRole("link", { name: "Sign in with OpenID Connect" })).toBeTruthy();
});
