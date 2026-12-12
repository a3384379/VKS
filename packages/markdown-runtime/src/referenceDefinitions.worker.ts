import { extractDefinitions } from "./referenceDefinitions";

self.onmessage = ({ data }: MessageEvent<string[]>) => {
  self.postMessage(data.map(extractDefinitions));
};
