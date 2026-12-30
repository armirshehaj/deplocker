import { Badge } from "@/components/shadcn/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/shadcn/table";
import useAPIOnMount from "@/lib/hooks/api";
import { formatDuration } from "@/lib/utils/times";
import {
  DeploymentList,
  DeploymentListItem,
  DeploymentStatus,
} from "@/schemas/deployments";
import { OrganizationSummary } from "@/schemas/organizations";
import { Rocket } from "lucide-react";
import { Link, useOutletContext } from "react-router-dom";
import * as z from "zod";
import MainHeader from "../sections/MainHeader";

type Status = z.infer<typeof DeploymentStatus>;

// How the pill of a finished deployment looks. One in progress is grey.
const finishedPills: Partial<
  Record<Status, React.ComponentProps<typeof Badge>>
> = {
  success: { className: "bg-green-700 text-white" },
  failed: { variant: "destructive" },
  cancelled: { variant: "outline" },
};

function StatusPill({ status }: { status: Status }) {
  return (
    <Badge variant="secondary" {...finishedPills[status]}>
      {status.replace("_", " ")}
    </Badge>
  );
}

interface DeploymentRowsProps {
  deployment: z.infer<typeof DeploymentListItem>;
}

// A deployment's row, and under it, when it failed, a line that says why
function DeploymentRows({ deployment }: DeploymentRowsProps) {
  const { application } = deployment;
  const triggered = new Date(deployment.started_at).toLocaleString();
  const failure =
    deployment.status === "failed" ? deployment.error_message : null;

  return (
    <>
      <TableRow className={failure ? "border-b-0" : undefined}>
        <TableCell>
          <StatusPill status={deployment.status} />
        </TableCell>
        <TableCell className="min-w-40 wrap-anywhere whitespace-normal">
          <Link
            to={`/dashboard/projects/${application.project.id}/applications/${application.id}`}
            className="font-medium hover:underline"
          >
            {application.name}
          </Link>
          <p className="text-muted-foreground">{application.project.name}</p>
        </TableCell>
        <TableCell className="min-w-60 wrap-anywhere whitespace-normal">
          {deployment.commit_hash ? (
            <>
              <code>{deployment.commit_hash.slice(0, 7)}</code>
              <p className="text-muted-foreground">
                {deployment.commit_subject}
              </p>
            </>
          ) : (
            "—"
          )}
        </TableCell>
        <TableCell>
          <time dateTime={deployment.started_at}>{triggered}</time>
        </TableCell>
        <TableCell>
          {deployment.completed_at
            ? formatDuration(deployment.started_at, deployment.completed_at)
            : "—"}
        </TableCell>
      </TableRow>
      {failure && (
        <TableRow>
          <TableCell colSpan={5} className="whitespace-normal">
            {/* Focusable, so that the keyboard can scroll a long message. As wide
                as the table's visible part, where it stays when the table is
                scrolled sideways. */}
            <div
              role="group"
              tabIndex={0}
              aria-label={`Why the deployment of ${application.name} triggered ${triggered} failed`}
              className="sticky left-2 max-h-40 w-[calc(100cqw-1rem)] overflow-y-auto wrap-anywhere whitespace-pre-wrap text-destructive"
            >
              {failure}
            </div>
          </TableCell>
        </TableRow>
      )}
    </>
  );
}

export function Deployments() {
  const organization = useOutletContext<z.infer<typeof OrganizationSummary>>();
  const [deployments, error] = useAPIOnMount(
    `${API_URL}/deployments?org_id=${organization.id}`,
    DeploymentList,
  );

  return (
    <>
      <MainHeader
        titleIcon={<Rocket />}
        title="Deployments"
        subtitle="Every deployment of the organization's applications, newest first"
      />
      {error && <p className="px-6 text-sm text-destructive">{error}</p>}
      {deployments && (
        <div className="@container px-6">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Status</TableHead>
                <TableHead>Application</TableHead>
                <TableHead>Commit</TableHead>
                <TableHead>Triggered</TableHead>
                <TableHead>Duration</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {deployments.map((deployment) => (
                <DeploymentRows key={deployment.id} deployment={deployment} />
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </>
  );
}
