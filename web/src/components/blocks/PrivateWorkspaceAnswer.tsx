import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { getOmnigentServerIdentity } from "@/lib/host";
import {
  authenticatedFetch,
  fetchSignedInUserId,
  getIdentityStatus,
  subscribeIdentity,
} from "@/lib/identity";
import { subscribeZofConnectionChanged } from "@/lib/zofConnectionEvents";

interface WorkspaceAnswerReference {
  roomId: string;
  reference: string;
}

export function parseWorkspaceAnswerPath(path: unknown): WorkspaceAnswerReference | null {
  if (typeof path !== "string") return null;
  const match =
    /^\/v1\/sessions\/([A-Za-z0-9_-]+)\/zof\/workspace-answers\/([A-Za-z0-9_-]{40,1024})$/.exec(
      path,
    );
  return match ? { roomId: match[1], reference: match[2] } : null;
}

const label = "View private workspace answer";

export function PrivateWorkspaceAnswer({ roomId, reference }: WorkspaceAnswerReference) {
  const currentRoom = useScopedConversationId();
  const identity = useSyncExternalStore(subscribeIdentity, getIdentityStatus);
  const server = getOmnigentServerIdentity();
  if (!server || currentRoom !== roomId || identity.kind !== "signedIn" || !identity.userId)
    return null;
  const path = `/v1/sessions/${encodeURIComponent(roomId)}/zof/workspace-answers/${reference}`;
  return (
    <AnswerDialog
      key={JSON.stringify([server, identity.userId, path])}
      path={path}
      viewerId={identity.userId}
    />
  );
}

type Answer = { status: "loading" | "unavailable" } | { status: "ready"; text: string };

function AnswerDialog({ path, viewerId }: { path: string; viewerId: string }) {
  const [answer, setAnswer] = useState<Answer | null>(null);
  const request = useRef<AbortController | null>(null);

  const isOpen = answer !== null;
  useEffect(() => {
    if (!isOpen) return;
    const clear = () => {
      request.current?.abort();
      setAnswer(null);
    };
    // A backgrounded page may be frozen before React commits a queued update.
    const clearBeforeFreeze = () => flushSync(clear);
    const onVisibility = () => {
      if (document.hidden) clearBeforeFreeze();
    };
    const unsubscribe = subscribeZofConnectionChanged(clear);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", clearBeforeFreeze);
    window.addEventListener("blur", clearBeforeFreeze);
    return () => {
      request.current?.abort();
      unsubscribe();
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", clearBeforeFreeze);
      window.removeEventListener("blur", clearBeforeFreeze);
    };
  }, [isOpen]);

  async function changeOpen(open: boolean) {
    request.current?.abort();
    if (!open) {
      setAnswer(null);
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    setAnswer({ status: "loading" });
    try {
      const response = await authenticatedFetch(path, {
        cache: "no-store",
        redirect: "error",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const data: unknown = await response.json();
      if (
        !data ||
        typeof data !== "object" ||
        !("answer" in data) ||
        typeof data.answer !== "string" ||
        !data.answer.trim()
      )
        throw new Error();
      if (controller.signal.aborted) return;
      if ((await fetchSignedInUserId()) !== viewerId) throw new Error();
      if (!controller.signal.aborted) setAnswer({ status: "ready", text: data.answer });
    } catch {
      if (!controller.signal.aborted) setAnswer({ status: "unavailable" });
    }
  }

  return (
    <Dialog open={isOpen} onOpenChange={(open) => void changeOpen(open)}>
      <DialogTrigger asChild>
        <Button type="button" variant="link" className="h-auto p-0">
          {label}
        </Button>
      </DialogTrigger>
      {answer && (
        <DialogContent aria-describedby={undefined} className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Private workspace answer</DialogTitle>
          </DialogHeader>
          {answer.status === "loading" && <p role="status">Loading answer…</p>}
          {answer.status === "unavailable" && (
            <p role="alert">This answer is unavailable for the current account.</p>
          )}
          {answer.status === "ready" && (
            <p className="max-h-[60vh] overflow-y-auto whitespace-pre-wrap wrap-anywhere">
              {answer.text}
            </p>
          )}
        </DialogContent>
      )}
    </Dialog>
  );
}
