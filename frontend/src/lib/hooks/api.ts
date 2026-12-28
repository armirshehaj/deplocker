import { useCallback, useEffect, useState } from "react";
import HttpRequest from "../api/http-request";
import * as z from "zod";
import { toast } from "react-toastify";
import { APICallParams } from "../api/types";

// Calls an endpoint on mount, whenever its URL changes and whenever `reload` is
// called. Returns the validated response, the error, which is also shown as a
// toast, and `reload`. Only the answer to the latest call counts.
export default function useAPIOnMount<S extends z.ZodType>(
  endpointURL: string,
  responseSchema: S,
  apiCallParams?: APICallParams,
) {
  const [response, setResponse] = useState<z.infer<S> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reloadCount, setReloadCount] = useState(0);

  const reload = useCallback(() => setReloadCount((count) => count + 1), []);

  useEffect(() => {
    let outdated = false;

    const callAPI = async () => {
      const request = new HttpRequest(endpointURL, apiCallParams);
      const [response, error] = await request.send(responseSchema);

      if (outdated) return;

      if (response) {
        setResponse(response);
        setError(null);
      }

      if (error) {
        setError(error);
        toast.error(error, { toastId: error });
      }
    };

    callAPI();

    return () => {
      outdated = true;
    };
    // The schema and the parameters are treated as fixed for the lifetime of
    // the component.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [endpointURL, reloadCount]);

  return [response, error, reload] as const;
}
