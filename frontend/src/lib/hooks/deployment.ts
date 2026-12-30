import { useEffect, useState } from "react";
import HttpRequest from "../api/http-request";
import { Deployment, finishedStatuses } from "@/schemas/deployments";
import * as z from "zod";

const READ_INTERVAL_MS = 2000;

// Deploys an application and follows the deployment until it finishes, then
// calls `onFinished`, which must stay the same function between renders. `error`
// is why the latest request failed. A read without a usable answer is repeated;
// one the API refuses ends the following.
export default function useDeploy(onFinished: () => void) {
  const [deployment, setDeployment] = useState<z.infer<
    typeof Deployment
  > | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [deploying, setDeploying] = useState<boolean>(false);
  const deploymentId = deployment?.id;

  const deploy = async (applicationId: string) => {
    setDeploying(true);
    setDeployment(null);
    setError(null);

    const request = new HttpRequest(
      `${API_URL}/applications/${applicationId}/deploy`,
    );
    const [started, error] = await request.send(Deployment);

    setDeployment(started);
    setError(error);
    setDeploying(started !== null);
  };

  useEffect(() => {
    if (!deploymentId) return;

    let outdated = false;
    let timer: ReturnType<typeof setTimeout>;

    const readDeployment = async () => {
      const request = new HttpRequest(`${API_URL}/deployments/${deploymentId}`);
      const [latest, error, errorBody] = await request.send(Deployment);

      if (outdated) return;

      setError(error);
      if (latest) setDeployment(latest);

      if (latest && finishedStatuses.includes(latest.status)) {
        setDeploying(false);
        onFinished();
      } else if (errorBody) {
        setDeployment(null);
        setDeploying(false);
      } else {
        timer = setTimeout(readDeployment, READ_INTERVAL_MS);
      }
    };

    timer = setTimeout(readDeployment, READ_INTERVAL_MS);

    return () => {
      outdated = true;
      clearTimeout(timer);
    };
  }, [deploymentId, onFinished]);

  return { deployment, error, deploying, deploy };
}
