import * as z from "zod";

const portRange = "The port must be a whole number from 1 to 65535.";

export const ApplicationCreateRequest = z.object({
  name: z.string().trim().min(1, "Give the application a name."),
  description: z.string(),
  git_url: z
    .string()
    .trim()
    .min(1, "Give the URL of the application's repository."),
  branch: z.string().trim().min(1, "Give the branch to deploy."),
  dockerfile_path: z.string().trim().min(1, "Give the path of the Dockerfile."),
  // Typed as text and sent as a number. An empty port reads as 0, which the
  // range refuses.
  port: z.coerce
    .number<string>(portRange)
    .int(portRange)
    .min(1, portRange)
    .max(65535, portRange),
  domain: z
    .string()
    .trim()
    .min(1, "Give the domain the application answers on."),
});

export const ApplicationStatus = z.enum([
  "created",
  "deploying",
  "running",
  "unhealthy",
  "stopped",
  "failed",
  "deleting",
]);

export const Application = z.object({
  id: z.uuid(),
  name: z.string().min(1),
  description: z.string(),
  domain: z.string(),
  status: ApplicationStatus,
});

export const ApplicationList = z.array(Application);

export const ApplicationDetails = Application.extend({
  git_url: z.string(),
  branch: z.string(),
  env_vars: z.record(z.string(), z.string()),
  // The domain that answers now and its full address, null while there is none.
  // `domain` is the one the next deployment will use.
  routed_domain: z.string().nullable(),
  url: z.string().nullable(),
  last_deployed_at: z.iso.datetime().nullable(),
});
