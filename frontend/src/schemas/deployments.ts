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
