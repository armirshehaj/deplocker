import * as z from "zod";

export const DeploymentStatus = z.enum([
  "pending",
  "cloning",
  "building",
  "deploying",
  "health_checking",
  "success",
  "failed",
  "cancelled",
]);

// A deployment with one of these statuses has ended
export const finishedStatuses: readonly z.infer<typeof DeploymentStatus>[] = [
  "success",
  "failed",
  "cancelled",
];

export const Deployment = z.object({
  id: z.uuid(),
  status: DeploymentStatus,
});

// A deployment as the history shows it, with the application it belongs to
export const DeploymentListItem = Deployment.extend({
  started_at: z.iso.datetime(),
  // Null until the deployment ends
  completed_at: z.iso.datetime().nullable(),
  // Null until the deployment's code is fetched
  commit_hash: z.string().nullable(),
  commit_subject: z.string().nullable(),
  error_message: z.string().nullable(),
  application: z.object({
    id: z.uuid(),
    name: z.string(),
    project: z.object({ id: z.uuid(), name: z.string() }),
  }),
});

export const DeploymentList = z.array(DeploymentListItem);
