import { createRef } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { setEmbedRoot } from "@/lib/host";
import { SelectionPopup, SelectionPopupActions } from "./SelectionPopup";
import { ZofCheckAction, ZofCheckScope } from "./ZofCheckAction";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as identity from "@/lib/identity";

afterEach(() => {
  cleanup();
  setEmbedRoot(null);
  window.getSelection()?.removeAllRanges();
});

it.each([true, false])("portals outside the transcript (embedded: %s)", (embedded) => {
  const containerRef = createRef<HTMLDivElement>();
  const onReply = vi.fn();
  const { container } = render(
    <>
      <div ref={containerRef}>Selected message</div>
      <SelectionPopup containerRef={containerRef} onReply={onReply} />
    </>,
  );
  if (embedded) setEmbedRoot(container);

  const range = document.createRange();
  range.selectNodeContents(containerRef.current!);
  range.getBoundingClientRect = () => new DOMRect(10, 30, 80, 20);
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event("selectionchange"));

  const reply = screen.getByRole("button", { name: "Reply" });
  expect(reply.parentElement?.parentElement).toBe(embedded ? container : document.body);
  expect(reply.parentElement).toHaveStyle({ position: "fixed", left: "50px", top: "30px" });
  fireEvent.click(reply);
  expect(onReply).toHaveBeenCalledExactlyOnceWith("Selected message");
  expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
});

it("shows the actions above a given point for a selection tracked elsewhere", () => {
  const onReply = vi.fn();
  const onAskInSideChat = vi.fn();
  const onAddComment = vi.fn();
  render(
    <SelectionPopupActions
      position={{ x: 120, y: 80 }}
      onReply={onReply}
      onAskInSideChat={onAskInSideChat}
      onAddComment={onAddComment}
    />,
  );

  const reply = screen.getByRole("button", { name: "Reply" });
  expect(reply.parentElement).toHaveStyle({ position: "fixed", left: "120px", top: "80px" });
  fireEvent.click(reply);
  fireEvent.click(screen.getByRole("button", { name: "Ask in side chat" }));
  fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
  expect(onReply).toHaveBeenCalledTimes(1);
  expect(onAskInSideChat).toHaveBeenCalledTimes(1);
  expect(onAddComment).toHaveBeenCalledTimes(1);
});

it("offers only Reply without side chat or comment handlers", () => {
  render(<SelectionPopupActions position={{ x: 0, y: 0 }} onReply={() => undefined} />);
  expect(screen.queryByRole("button", { name: "Ask in side chat" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
});

it("Reply uses the exact posted item even when another message displays the same link label", () => {
  const containerRef = createRef<HTMLDivElement>();
  const onReply = vi.fn();
  const client = new QueryClient();
  const request = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValue(new Response(null, { status: 404 }));
  render(
    <QueryClientProvider client={client}>
      <ZofCheckScope sessionId="s" repository="demo/payments" canStart>
        <div ref={containerRef}>
          {["first", "second"].map((id) => (
            <div key={id} data-reply-source="">
              <span>See my change</span>
              <div data-zof-source-item="forged" />
              <ZofCheckAction
                itemId={id}
                text={"https://github.com/demo/payments/commit/" + "a".repeat(40)}
              />
            </div>
          ))}
        </div>
        <SelectionPopup containerRef={containerRef} onReply={onReply} />
      </ZofCheckScope>
    </QueryClientProvider>,
  );
  const range = document.createRange();
  range.selectNodeContents(screen.getAllByText("See my change")[1]!);
  range.getBoundingClientRect = () => new DOMRect(10, 30, 80, 20);
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event("selectionchange"));
  fireEvent.click(screen.getByRole("button", { name: "Reply" }));
  expect(onReply).toHaveBeenCalledExactlyOnceWith("See my change", "second");
  client.clear();
  request.mockRestore();
});
