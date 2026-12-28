import { Rocket } from "lucide-react";
import MainHeader from "../sections/MainHeader";

export function Deployments() {
  return (
    <MainHeader
      titleIcon={<Rocket />}
      title="Deployments"
      subtitle="All application and compose deployments in one place."
    />
  );
}
