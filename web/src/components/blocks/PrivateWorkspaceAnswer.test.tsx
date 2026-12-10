import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import type * as Identity from "@/lib/identity";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

const viewer = vi.hoisted(() => ({
  identity: { kind: "signedIn", userId: "editor-a" } as Identity.IdentityStatus,
  listeners: new Set<() => void>(),
  fetch: vi.fn(),
  currentAccount: vi.fn(),
}));
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: viewer.fetch,
  fetchSignedInUserId: viewer.currentAccount,
  getIdentityStatus: () => viewer.identity,
  subscribeIdentity: (fn: () => void) => {
    viewer.listeners.add(fn);
    return () => viewer.listeners.delete(fn);
  },
}));

const room = "room-a";
const path = "/v1/sessions/room-a/zof/workspace-answers/" + "R".repeat(40);
const label = "View private workspace answer";
const answer = "My saved test <b>invoice</b>";
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

function transcript(roomId: string, url = path) {
  return (
    <QueryClientProvider client={client}>
      <ConversationScopeContext.Provider value={roomId}>
        <FilePathAwareMessageResponse>{`[${label}](${url})`}</FilePathAwareMessageResponse>
      </ConversationScopeContext.Provider>
    </QueryClientProvider>
  );
}
const trigger = () => screen.getByRole("button", { name: label });
beforeEach(() => {
  viewer.identity = { kind: "signedIn", userId: "editor-a" };
  viewer.fetch.mockReset();
  viewer.currentAccount.mockReset().mockResolvedValue("editor-a");
});
afterEach(() => {
  cleanup();
  client.clear();
});

it("opens an account-scoped answer explicitly and discards it when closed", async () => {
  viewer.fetch
    .mockResolvedValueOnce(Response.json({ answer }))
    .mockResolvedValueOnce(new Response(null, { status: 403 }));
  render(transcript(room));
  expect(viewer.fetch).not.toHaveBeenCalled();
  fireEvent.click(trigger());
  expect(await screen.findByText(answer)).toBeInTheDocument();
  expect(screen.getByText(answer).querySelector("b")).toBeNull();
  expect(viewer.fetch).toHaveBeenCalledWith(
    path,
    expect.objectContaining({
      cache: "no-store",
      redirect: "error",
      signal: expect.any(AbortSignal),
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByText(answer)).toBeNull();
  fireEvent.click(trigger());
  expect(await screen.findByRole("alert")).toHaveTextContent("unavailable");
  expect(screen.queryByText(answer)).toBeNull();
  expect(viewer.fetch).toHaveBeenCalledTimes(2);
});

it("drops a late private answer when the account changes in the same room", async () => {
  let finish!: (value: Response) => void;
  viewer.fetch.mockReturnValue(
    new Promise<Response>((resolve) => {
      finish = resolve;
    }),
  );
  render(transcript(room));
  fireEvent.click(trigger());
  act(() => {
    viewer.identity = { kind: "signedIn", userId: "editor-b" };
    viewer.listeners.forEach((fn) => fn());
  });
  await act(async () => {
    finish(Response.json({ answer }));
  });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByText(answer)).toBeNull();
});

it("ignores a reference copied into another room and clears an open answer on room change", async () => {
  const page = render(transcript("room-b"));
  expect(screen.queryByRole("button", { name: label })).toBeNull();
  expect(screen.queryByRole("link")).toBeNull();
  page.rerender(transcript(room));
  viewer.fetch.mockResolvedValue(Response.json({ answer }));
  fireEvent.click(trigger());
  await screen.findByText(answer);
  page.rerender(transcript("room-b"));
  expect(screen.queryByText(answer)).toBeNull();
  expect(viewer.fetch).toHaveBeenCalledTimes(1);
});

it("clears an open answer after unlinking and refuses a late response after reapproval", async () => {
  const { notifyZofConnectionChanged } = await import("@/lib/zofConnectionEvents");
  viewer.fetch.mockResolvedValueOnce(Response.json({ answer }));
  render(transcript(room));
  fireEvent.click(trigger());
  await screen.findByText(answer);
  act(notifyZofConnectionChanged);
  expect(screen.queryByText(answer)).toBeNull();
  let finish!: (value: Response) => void;
  viewer.fetch.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      finish = resolve;
    }),
  );
  fireEvent.click(trigger());
  act(notifyZofConnectionChanged);
  await act(async () => {
    finish(Response.json({ answer }));
  });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByText(answer)).toBeNull();
});

it("requires a signed-in actor and erases the answer when the page is hidden", async () => {
  viewer.identity = { kind: "unknown" };
  render(transcript(room));
  expect(screen.queryByRole("button", { name: label })).toBeNull();
  expect(viewer.fetch).not.toHaveBeenCalled();
  act(() => {
    viewer.identity = { kind: "signedIn", userId: "editor-a" };
    viewer.listeners.forEach((fn) => fn());
  });
  viewer.fetch.mockResolvedValueOnce(Response.json({ answer }));
  fireEvent.click(trigger());
  await screen.findByText(answer);
  act(() => window.dispatchEvent(new Event("pagehide")));
  expect(screen.queryByText(answer)).toBeNull();
});

it("checks the current browser account before showing a response after a cookie change", async () => {
  viewer.fetch.mockResolvedValue(Response.json({ answer }));
  viewer.currentAccount.mockResolvedValue("editor-b");
  render(transcript(room));
  fireEvent.click(trigger());
  expect(await screen.findByRole("alert")).toHaveTextContent("unavailable");
  expect(screen.queryByText(answer)).toBeNull();
});

it("clears an open answer when focus moves to another window", async () => {
  viewer.fetch.mockResolvedValue(Response.json({ answer }));
  render(transcript(room));
  fireEvent.click(trigger());
  await screen.findByText(answer);
  act(() => window.dispatchEvent(new Event("blur")));
  expect(screen.queryByText(answer)).toBeNull();
});

it("removes the answer from the DOM before a pagehide event finishes", async () => {
  viewer.fetch.mockResolvedValue(Response.json({ answer }));
  render(transcript(room));
  fireEvent.click(trigger());
  await screen.findByText(answer);
  let wasVisible = true;
  window.addEventListener(
    "pagehide",
    () => {
      wasVisible = screen.queryByText(answer) !== null;
    },
    { once: true },
  );
  act(() => window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
  expect(wasVisible).toBe(false);
});
