import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { subscribeZofConnectionChanged } from "@/lib/zofConnectionEvents";
import { ZofWorkspaceConnection } from "./ZofWorkspaceConnection";

const inactive = { enabled: true, connected: false };
const linked = {
  enabled: true,
  connected: true,
  account: { userId: "viewer-7", companyId: "company-4", companyName: "Example Company" },
};
const grant = {
  userCode: "ABCD-EFGH",
  verificationUri: "https://console.example.test/device",
  interval: 1,
  expiresIn: 30,
};
let user: string | null;
const subscribers = new Set<() => void>();
const path = (action: string) => `/v1/connections/zof/${action}`;
const mount = () =>
  render(
    <MemoryRouter>
      <ZofWorkspaceConnection />
    </MemoryRouter>,
  );
const tick = async (ms = 0) => {
  await act(() => vi.advanceTimersByTimeAsync(ms));
};

beforeEach(() => {
  vi.useFakeTimers();
  user = "reader-a";
  vi.spyOn(identity, "getIdentityStatus").mockImplementation(() =>
    user ? { kind: "signedIn", userId: user } : { kind: "signedOut" },
  );
  vi.spyOn(identity, "resolveIdentity").mockImplementation(async () => user);
  vi.spyOn(identity, "subscribeIdentity").mockImplementation((listener) => {
    subscribers.add(listener);
    return () => {
      subscribers.delete(listener);
    };
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("waits for Console approval and authoritative status, then disconnects using this viewer's session", async () => {
  const changed = vi.fn();
  const unsubscribe = subscribeZofConnectionChanged(changed);
  let confirm: ((r: Response) => void) | undefined;
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(Response.json({ ...grant, deviceCode: "not-for-display" }))
    .mockResolvedValueOnce(Response.json({ status: "pending" }))
    .mockResolvedValueOnce(Response.json({ status: "slow_down" }))
    .mockResolvedValueOnce(Response.json({ status: "connected" }))
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          confirm = resolve;
        }),
    )
    .mockResolvedValueOnce(Response.json({ connected: false }))
    .mockResolvedValueOnce(Response.json(inactive));
  mount();
  await tick();
  expect(changed).toHaveBeenCalledTimes(1);
  changed.mockClear();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  expect(screen.getByText(grant.userCode)).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open Zof Console" })).toHaveAttribute(
    "href",
    grant.verificationUri,
  );
  expect(screen.queryByText("not-for-display")).toBeNull();
  await tick(1000);
  await tick(1000);
  await tick(5999);
  expect(fetch).toHaveBeenCalledTimes(4);
  expect(changed).not.toHaveBeenCalled();
  await tick(1);
  expect(screen.queryByText(grant.userCode)).toBeNull();
  expect(screen.queryByRole("button", { name: "Disconnect Zof workspace" })).toBeNull();
  await act(async () => confirm!(Response.json({ ...linked, token: "private-value" })));
  expect(screen.getByText("Example Company")).toBeTruthy();
  expect(screen.getByText("viewer-7")).toBeTruthy();
  expect(screen.queryByText("private-value")).toBeNull();
  expect(changed).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Disconnect Zof workspace" }));
  expect(screen.queryByText("viewer-7")).toBeNull();
  await tick();
  expect(screen.getByRole("button", { name: "Connect Zof workspace" })).toBeTruthy();
  expect(changed).toHaveBeenCalledTimes(2);
  unsubscribe();
  const expected = ["status", "connect", "poll", "poll", "poll", "status", "disconnect", "status"];
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(expected.map(path));
  fetch.mock.calls.forEach(([, init], i) => {
    expect(init?.method).toBe(expected[i] === "status" ? "GET" : "POST");
    if (expected[i] !== "status") expect(init?.body).toBe("{}");
  });
});

it("clears linked identity after revocation or a failed status read; ignores a prior user's in-flight status", async () => {
  let finish: ((r: Response) => void) | undefined;
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(linked))
    .mockResolvedValueOnce(new Response("private server detail", { status: 403 }))
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce(Response.json(inactive));
  mount();
  await tick();
  expect(screen.getByText("viewer-7")).toBeTruthy();
  fireEvent.focus(window);
  await tick();
  expect(screen.queryByText("viewer-7")).toBeNull();
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByText("private server detail")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry connection status" }));
  await tick();
  act(() => {
    user = "reader-b";
    subscribers.forEach((notify) => notify());
  });
  await tick();
  await act(async () => finish!(Response.json(linked)));
  expect(screen.queryByText("Example Company")).toBeNull();
  expect(screen.getByRole("button", { name: "Connect Zof workspace" })).toBeTruthy();
  expect(fetch.mock.calls.every(([url]) => url === path("status"))).toBe(true);
});

it.each(["denied", "expired"] as const)(
  "discards the code on %s and lets the user start again",
  async (outcome) => {
    vi.spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json(inactive))
      .mockResolvedValueOnce(Response.json(grant))
      .mockResolvedValueOnce(Response.json({ status: outcome }));
    mount();
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
    await tick();
    await tick(1000);
    expect(screen.queryByText(grant.userCode)).toBeNull();
    expect(screen.getByRole("button", { name: "Connect Zof workspace" })).toBeTruthy();
  },
);

it("expires an unconfirmed device approval even when a poll has stalled", async () => {
  let finish: ((r: Response) => void) | undefined;
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(Response.json({ ...grant, expiresIn: 2 }))
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
  mount();
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  await tick(1000);
  await tick(1000);
  expect(screen.getByText("Approval code expired.")).toBeTruthy();
  expect(screen.queryByText(grant.userCode)).toBeNull();
  await act(async () => finish!(Response.json({ status: "connected" })));
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("cancels pending approval on sign-out and never polls it as the next viewer", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(Response.json(grant));
  mount();
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  act(() => {
    user = null;
    subscribers.forEach((notify) => notify());
  });
  await tick(10000);
  expect(screen.queryByText(grant.userCode)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("removes a revoked company on the next visible status check without another click", async () => {
  const changed = vi.fn();
  const unsubscribe = subscribeZofConnectionChanged(changed);
  vi.spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(linked))
    .mockResolvedValueOnce(Response.json(inactive));
  mount();
  await tick();
  expect(screen.getByText("Example Company")).toBeTruthy();
  await tick(60_000);
  expect(screen.queryByText("Example Company")).toBeNull();
  expect(screen.getByRole("button", { name: "Connect Zof workspace" })).toBeTruthy();
  expect(changed).toHaveBeenCalledTimes(1);
  unsubscribe();
});

it("lets the viewer clear a retained revoked link before reconnecting", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ connected: false }))
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(Response.json(grant));
  mount();
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  expect(fetch).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole("button", { name: "Disconnect Zof workspace" }));
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  expect(screen.getByText(grant.userCode)).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(
    ["status", "connect", "disconnect", "status", "connect"].map(path),
  );
});

it("hides invalid approval links and never polls a rejected challenge", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json(inactive))
    .mockResolvedValueOnce(
      Response.json({ ...grant, verificationUri: "http://insecure.example.test/approve" }),
    );
  mount();
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Connect Zof workspace" }));
  await tick();
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.queryByText(grant.userCode)).toBeNull();
  await tick(30_000);
  expect(fetch).toHaveBeenCalledTimes(2);
});
