// Tests for RegisterPage (the /register?invite=… invite-redemption page).
//
// Mirrors LoginPage.test.tsx: window.location.href is stubbed so success
// navigation is observable without jsdom navigating. The page calls
// register() from accountsApi; success hard-navigates to "/", failure shows a
// role="alert". The page also gates on the invite query param (missing → alert,
// no form).

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RegisterPage } from "./RegisterPage";
import * as accountsApi from "@/lib/accountsApi";
import { FALLBACK_SERVER_INFO, type Branding } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";

vi.mock("@/lib/accountsApi", () => ({ register: vi.fn() }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: vi.fn(() => false) }));

const ORIGIN = "https://app.example.com";
let hrefWrites: string[];
let originalLocation: Location;

function renderRegisterAt(search: string, branding: Branding | null = null) {
  return render(
    <MemoryRouter initialEntries={[`/register${search}`]}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, branding }}>
        <RegisterPage />
      </CapabilitiesProvider>
    </MemoryRouter>,
  );
}

function fillForm(username: string, password: string, confirm: string) {
  fireEvent.change(screen.getByLabelText(/username/i), { target: { value: username } });
  fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: password } });
  fireEvent.change(screen.getByLabelText(/confirm password/i), { target: { value: confirm } });
}

beforeEach(() => {
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
  hrefWrites = [];
  originalLocation = window.location;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      origin: ORIGIN,
      set href(value: string) {
        hrefWrites.push(value);
      },
      get href() {
        return hrefWrites[hrefWrites.length - 1] ?? `${ORIGIN}/register`;
      },
    },
  });
  vi.mocked(accountsApi.register).mockResolvedValue({
    ok: true,
    user: { id: "alice", is_admin: false },
    token: "t",
    expires_in: 3600,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  // useLoginV2 persists ?login-v2 to localStorage — clear it so the v2 flag
  // doesn't leak into the v1 tests (which assume the default-off state).
  try {
    window.localStorage.clear();
  } catch {
    /* jsdom localStorage always present, but be safe */
  }
  Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
});

describe("RegisterPage", () => {
  it("shows an invite-required alert and no form when the invite token is missing", () => {
    renderRegisterAt("");
    expect(screen.getByRole("alert")).toHaveTextContent(/invite token/i);
    expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument();
  });

  it("renders the form when an invite token is present", () => {
    renderRegisterAt("?invite=tok123");
    expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /create account/i })).toBeInTheDocument();
  });

  it("disables submit until a username and an 8+ char password are entered", () => {
    renderRegisterAt("?invite=tok123");
    const submit = screen.getByRole("button", { name: /create account/i });
    expect(submit).toBeDisabled();

    fillForm("alice", "short", "short");
    expect(submit).toBeDisabled(); // password < 8

    fillForm("alice", "longenough", "longenough");
    expect(submit).toBeEnabled();
  });

  it("blocks submit and shows an error when the passwords don't match", () => {
    renderRegisterAt("?invite=tok123");
    fillForm("alice", "longenough", "different1");
    fireEvent.click(screen.getByRole("button", { name: /create account/i }));

    expect(screen.getByRole("alert")).toHaveTextContent("Passwords don't match.");
    expect(accountsApi.register).not.toHaveBeenCalled();
  });

  it("redeems the invite and navigates home on success", async () => {
    renderRegisterAt("?invite=tok123");
    fillForm("alice", "longenough", "longenough");
    fireEvent.click(screen.getByRole("button", { name: /create account/i }));

    await waitFor(() =>
      expect(accountsApi.register).toHaveBeenCalledWith({
        invite: "tok123",
        username: "alice",
        password: "longenough",
      }),
    );
    await waitFor(() => expect(hrefWrites[0]).toBe("/"));
  });

  it("surfaces the server error on failure and does not navigate", async () => {
    vi.mocked(accountsApi.register).mockResolvedValue({
      ok: false,
      error: "invite expired",
      status: 400,
    });
    renderRegisterAt("?invite=tok123");
    fillForm("alice", "longenough", "longenough");
    fireEvent.click(screen.getByRole("button", { name: /create account/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent("invite expired");
    expect(hrefWrites).toHaveLength(0);
  });
});

describe.each([
  { name: "Omnigent", branding: null },
  {
    name: "Zof",
    branding: {
      app_name: "Zof",
      heading: null,
      logos: { main: "/v1/branding/logo/main", loading: null, favicon: null },
      powered_by: true,
    },
  },
])("invite branding for $name", ({ name, branding }) => {
  it("names the server on the registration form", () => {
    renderRegisterAt("?invite=test", branding);
    expect(screen.getByText(`You were invited to join this ${name} server.`)).toBeVisible();
  });

  it.each(["desktop", "mobile"])("shows the invite branding on %s through acceptance", (layout) => {
    vi.mocked(useIsMobileViewport).mockReturnValue(layout === "mobile");
    renderRegisterAt("?invite=test&login-v2=1", branding);
    expect(
      screen.getByText(`Connect to their ${name} server to start collaborating.`),
    ).toBeVisible();
    const logo = screen.getByAltText(name);
    if (layout === "desktop") {
      expect(screen.getByRole("region", { name: `${name} onboarding` })).toContainElement(logo);
    }
    if (branding) {
      expect(logo).toHaveAttribute("src", branding.logos.main);
      expect(screen.queryByAltText("Omnigent")).toBeNull();
    } else {
      expect(logo.getAttribute("src")).toContain("omnigent-starfish-icon");
    }
    fireEvent.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(screen.getByText(`You were invited to join this ${name} server.`)).toBeVisible();
    expect(screen.getByAltText(name)).toBe(logo);
    expect(accountsApi.register).not.toHaveBeenCalled();
  });
});

describe("RegisterPage v2 (?login-v2=1) flow", () => {
  it("shows the 'Join your team' landing first, not the form", () => {
    renderRegisterAt("?invite=tok123&login-v2=1");
    expect(screen.getByRole("heading", { name: /join your team/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /accept invitation/i })).toBeInTheDocument();
    // The form isn't rendered until the invite is accepted.
    expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument();
  });

  it("advances to the form on Accept, then redeems and navigates home", async () => {
    renderRegisterAt("?invite=tok123&login-v2=1");
    fireEvent.click(screen.getByRole("button", { name: /accept invitation/i }));

    // Form now shown; complete it.
    fillForm("alice", "longenough", "longenough");
    fireEvent.click(screen.getByRole("button", { name: /create account/i }));

    await waitFor(() =>
      expect(accountsApi.register).toHaveBeenCalledWith({
        invite: "tok123",
        username: "alice",
        password: "longenough",
      }),
    );
    await waitFor(() => expect(hrefWrites[0]).toBe("/"));
  });

  it("surfaces a redeem error after Accept and does not navigate", async () => {
    vi.mocked(accountsApi.register).mockResolvedValue({
      ok: false,
      error: "invite expired",
      status: 400,
    });
    renderRegisterAt("?invite=tok123&login-v2=1");
    fireEvent.click(screen.getByRole("button", { name: /accept invitation/i }));
    fillForm("alice", "longenough", "longenough");
    fireEvent.click(screen.getByRole("button", { name: /create account/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent("invite expired");
    expect(hrefWrites).toHaveLength(0);
  });

  it("skips the landing and shows the invite-required error when the token is missing", () => {
    renderRegisterAt("?login-v2=1");
    expect(screen.queryByRole("button", { name: /accept invitation/i })).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/invite token/i);
  });
});
