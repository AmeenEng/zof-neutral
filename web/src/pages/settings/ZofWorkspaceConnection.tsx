import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Button } from "@/components/ui/button";
import { getIdentityStatus, resolveIdentity, subscribeIdentity } from "@/lib/identity";
import { getOmnigentServerIdentity, getOmnigentHostGeneration } from "@/lib/host";
import { notifyZofConnectionChanged } from "@/lib/zofConnectionEvents";
import {
  disconnectZofWorkspace,
  pollZofWorkspaceApproval,
  startZofWorkspaceApproval,
  zofWorkspaceStatus,
  ZofConnectionConflict,
  type WorkspaceStatus,
  type WorkspaceApproval,
} from "@/lib/zofWorkspaceConnection";
import { SettingsEntryLabel, SettingsItem } from "./search/SettingsItem";
import { ZOF_CONNECTION_ENTRY as entry } from "./search/catalog/integrations";
import { settingsControlProps } from "./search/settingsControl";

type View =
  | WorkspaceStatus
  | { kind: "status" | "start" | "disconnect" | "error" | "conflict" | "denied" | "expired" }
  | { kind: "approval"; approval: WorkspaceApproval };

function currentViewer() {
  const viewer = getIdentityStatus();
  return viewer.kind === "signedIn" ? viewer.userId : null;
}

function OpenZofConsole({ href }: { href: string }) {
  return (
    <Button size="sm" asChild>
      <a
        {...settingsControlProps(entry, "approve")}
        href={href}
        target="_blank"
        rel="noopener noreferrer"
      >
        {entry.parts.approve}
      </a>
    </Button>
  );
}

function WorkspaceSetup() {
  return (
    <>
      <p role="status" className="text-sm text-muted-foreground">
        You can sign in to Zof Console now. An administrator must enable workspace sign-in to link
        your account here.
      </p>
      <OpenZofConsole href="https://console.zof.ai/" />
    </>
  );
}

export function ZofWorkspaceConnection({ configured = true }: { configured?: boolean }) {
  const viewer = useSyncExternalStore(subscribeIdentity, currentViewer);
  useEffect(() => {
    if (configured) void resolveIdentity();
  }, [configured]);
  const server = getOmnigentServerIdentity() ?? getOmnigentHostGeneration();
  return (
    <SettingsItem entry={entry} className="flex flex-col items-start gap-3">
      <SettingsEntryLabel entry={entry} labelClassName="text-sm" />
      {!configured ? (
        <WorkspaceSetup />
      ) : viewer ? (
        <WorkspaceControls key={JSON.stringify([server, viewer])} />
      ) : (
        <p className="text-sm text-muted-foreground">
          Sign in to Neutral to manage your Zof connection.
        </p>
      )}
    </SettingsItem>
  );
}

function WorkspaceControls() {
  const [view, setView] = useState<View>({ kind: "status" });
  // A first refusal can invalidate an answer opened in another tab before Settings mounted.
  const lastAccount = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: number | undefined;
    let expiry: number | undefined;
    const fail = (error: unknown) => {
      if (signal.aborted) return;
      if (lastAccount.current !== null || view.kind === "disconnect") notifyZofConnectionChanged();
      lastAccount.current = null;
      setView({ kind: error instanceof ZofConnectionConflict ? "conflict" : "error" });
    };
    async function request() {
      if (view.kind === "status") {
        const status = await zofWorkspaceStatus(signal);
        if (signal.aborted) return;
        const account =
          status.kind === "connected" ? JSON.stringify([status.companyId, status.userId]) : null;
        if (lastAccount.current === undefined ? account === null : lastAccount.current !== account)
          notifyZofConnectionChanged();
        lastAccount.current = account;
        setView(status);
      } else if (view.kind === "start") {
        const approval = await startZofWorkspaceApproval(signal);
        if (!signal.aborted) setView({ kind: "approval", approval });
      } else if (view.kind === "disconnect") {
        await disconnectZofWorkspace(signal);
        if (!signal.aborted) {
          lastAccount.current = null;
          notifyZofConnectionChanged();
          setView({ kind: "status" });
        }
      }
    }
    if (view.kind === "approval") {
      const approval = view.approval;
      let interval = approval.interval;
      const expire = () => {
        controller.abort();
        notifyZofConnectionChanged();
        setView({ kind: "expired" });
      };
      async function poll() {
        if (Date.now() >= approval.expiresAt) {
          expire();
          return;
        }
        const status = await pollZofWorkspaceApproval(signal);
        if (signal.aborted) return;
        if (Date.now() >= approval.expiresAt) {
          expire();
          return;
        }
        if (status === "pending" || status === "slow_down") {
          if (status === "slow_down") interval += 5000;
          timer = window.setTimeout(() => void poll().catch(fail), interval);
        } else {
          if (status === "connected") lastAccount.current = undefined;
          if (status === "connected" || status === "expired") notifyZofConnectionChanged();
          setView({ kind: status === "connected" ? "status" : status });
        }
      }
      expiry = window.setTimeout(expire, Math.max(0, approval.expiresAt - Date.now()));
      timer = window.setTimeout(() => void poll().catch(fail), interval);
    } else {
      void request().catch(fail);
    }
    const refresh = () => {
      if (
        !document.hidden &&
        (view.kind === "connected" || view.kind === "disconnected" || view.kind === "error")
      )
        setView({ kind: "status" });
    };
    if (view.kind === "connected" && !document.hidden) timer = window.setTimeout(refresh, 60_000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      window.clearTimeout(expiry);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [view]);

  const action = (
    part: "connect" | "disconnect" | "retry",
    kind: "start" | "disconnect" | "status",
  ) => (
    <Button
      size="sm"
      variant="outline"
      {...settingsControlProps(entry, part)}
      onClick={() => setView({ kind })}
    >
      {entry.parts[part]}
    </Button>
  );
  if (view.kind === "approval")
    return (
      <>
        <p className="text-sm" role="status">
          Enter <code className="font-semibold">{view.approval.userCode}</code> in Zof Console to
          approve this connection.
        </p>
        <OpenZofConsole href={view.approval.verificationUri} />
      </>
    );
  if (view.kind === "connected")
    return (
      <>
        <dl className="text-sm">
          <dt className="text-muted-foreground">{view.companyName ? "Company" : "Company ID"}</dt>
          <dd>{view.companyName || view.companyId}</dd>
          <dt className="mt-1 text-muted-foreground">Zof user ID</dt>
          <dd>{view.userId}</dd>
        </dl>
        {action("disconnect", "disconnect")}
      </>
    );
  if (view.kind === "disconnected") return action("connect", "start");
  if (view.kind === "conflict")
    return (
      <>
        <p role="status" className="text-sm">
          The saved connection changed. Check its status or disconnect before connecting again.
        </p>
        {action("retry", "status")}
        {action("disconnect", "disconnect")}
      </>
    );
  if (view.kind === "denied" || view.kind === "expired")
    return (
      <>
        <p role="status" className="text-sm">
          {view.kind === "denied" ? "Connection request denied." : "Approval code expired."}
        </p>
        {action("connect", "start")}
      </>
    );
  if (view.kind === "error")
    return (
      <>
        <p role="alert" className="text-sm">
          Zof workspace connection unavailable.
        </p>
        {action("retry", "status")}
      </>
    );
  if (view.kind === "disabled") return <WorkspaceSetup />;
  return (
    <p role="status" className="text-sm text-muted-foreground">
      {view.kind === "disconnect"
        ? "Disconnecting…"
        : view.kind === "start"
          ? "Requesting approval…"
          : "Checking connection…"}
    </p>
  );
}
