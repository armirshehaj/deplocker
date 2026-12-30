import { Button } from "@/components/shadcn/button";
import useAPIOnMount from "@/lib/hooks/api";
import useDeploy from "@/lib/hooks/deployment";
import { ApplicationDetails as ApplicationDetailsSchema } from "@/schemas/applications";
import { AppWindow, Eye, EyeOff, Loader2, Rocket } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import MainHeader from "../sections/MainHeader";

// The same for every value, so it does not tell how long the value is
const MASK = "••••••••";

interface DetailProps {
  label: string;
  children: React.ReactNode;
}

function Detail({ label, children }: DetailProps) {
  return (
    <div className="border-t py-4">
      <dt className="text-sm text-muted-foreground">{label}</dt>
      <dd className="break-words">{children}</dd>
    </div>
  );
}

interface ExternalLinkProps {
  href: string;
  children: React.ReactNode;
}

function ExternalLink({ href, children }: ExternalLinkProps) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      className="underline underline-offset-4"
    >
      {children}
    </a>
  );
}

// The address is free text: only an https one is safe to open as a link
function Repository({ address }: { address: string }) {
  if (!address.startsWith("https://")) return address;

  return <ExternalLink href={address}>{address}</ExternalLink>;
}

interface EnvironmentVariableProps {
  name: string;
  value: string;
}

// The value can be a secret, so it is shown only while revealed
function EnvironmentVariable({ name, value }: EnvironmentVariableProps) {
  const [revealed, setRevealed] = useState<boolean>(false);

  return (
    <li className="flex items-start gap-3 font-mono text-sm">
      <span className="max-w-1/2 shrink-0 break-all">{name}</span>
      <span className="min-w-0 break-all whitespace-pre-wrap">
        {revealed ? value : MASK}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className="cursor-pointer"
        aria-label={`${revealed ? "Hide" : "Reveal"} ${name}`}
        onClick={() => setRevealed(!revealed)}
      >
        {revealed ? <EyeOff /> : <Eye />}
      </Button>
    </li>
  );
}

interface ApplicationPageProps {
  projectId: string;
  applicationId: string;
}

function ApplicationPage({ projectId, applicationId }: ApplicationPageProps) {
  // The id comes from the browser's address, where a link can put any text.
  // Encoded, it cannot lead to another address of the API.
  const [application, error, reload] = useAPIOnMount(
    `${API_URL}/applications/${encodeURIComponent(applicationId)}`,
    ApplicationDetailsSchema,
  );
  const {
    deployment,
    error: deployError,
    deploying,
    deploy,
  } = useDeploy(reload);
  const variables = Object.entries(application?.env_vars ?? {});

  return (
    <>
      <Link
        to={`/dashboard/projects/${encodeURIComponent(projectId)}`}
        className="mx-6 self-start text-sm text-muted-foreground hover:underline"
      >
        Back to applications
      </Link>
      {error && <p className="px-6 text-sm text-destructive">{error}</p>}
      {application && (
        <>
          <div>
            <MainHeader
              titleIcon={<AppWindow />}
              title={application.name}
              subtitle={application.description}
              actionButton={
                <Button
                  type="button"
                  className="cursor-pointer"
                  disabled={deploying}
                  onClick={() => deploy(application.id)}
                >
                  {deploying ? (
                    <Loader2 className="animate-spin" />
                  ) : (
                    <Rocket />
                  )}
                  Deploy
                </Button>
              }
            />
            {/* Always on the page, so that screen readers announce each status */}
            <p role="status" className="px-6 text-sm">
              {deployment &&
                `Deployment: ${deployment.status.replace("_", " ")}`}
            </p>
            {deployError && (
              <p role="alert" className="px-6 text-sm text-destructive">
                {deployError}
              </p>
            )}
          </div>
          <dl className="px-6">
            <Detail label="Status">{application.status}</Detail>
            <Detail label="Domain">
              {application.url && (
                <ExternalLink href={application.url}>
                  {application.routed_domain}
                </ExternalLink>
              )}
              {application.domain !== application.routed_domain && (
                <p>{application.domain} from the next deployment</p>
              )}
            </Detail>
            <Detail label="Last deployed">
              {application.last_deployed_at ? (
                <time dateTime={application.last_deployed_at}>
                  {new Date(application.last_deployed_at).toLocaleString()}
                </time>
              ) : (
                "Never"
              )}
            </Detail>
            <Detail label="Repository">
              <Repository address={application.git_url} />
            </Detail>
            <Detail label="Branch">{application.branch}</Detail>
            <Detail label="Environment variables">
              {variables.length > 0 ? (
                <ul className="flex flex-col gap-2">
                  {variables.map(([name, value]) => (
                    <EnvironmentVariable key={name} name={name} value={value} />
                  ))}
                </ul>
              ) : (
                "None"
              )}
            </Detail>
          </dl>
        </>
      )}
    </>
  );
}

export function ApplicationDetails() {
  const { projectId = "", applicationId = "" } = useParams();

  // The key gives each application a page of its own, which never shows
  // another's data or keeps its values revealed
  return (
    <ApplicationPage
      key={applicationId}
      projectId={projectId}
      applicationId={applicationId}
    />
  );
}
