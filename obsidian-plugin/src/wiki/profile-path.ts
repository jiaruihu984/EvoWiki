import type { PluginData } from "../settings";
import type { UiLanguage } from "../i18n";
import { profileNoteName } from "./profile-note";
import { userFolder } from "./note/user-folder";
export interface ProfilePathPort { exists(path: string): boolean; rename(from: string, to: string): Promise<void>; save(): Promise<void> }
/**
 * A note's persisted identity owns its path. The language only chooses its initial name. A path left outside the notes
 * folder (the folder setting changed) follows it under the same name; the file moves along when the new place is free.
 */
export async function resolveProfilePath(data: Pick<PluginData, "settings" | "profilePaths" | "profileBases">, language: UiLanguage, port: ProfilePathPort): Promise<string> {
  const identity = JSON.stringify([data.settings.serverUrl, data.settings.userId]);
  const paths = data.profilePaths ??= {};
  const folder = userFolder(data.settings);
  const stored = paths[identity];
  if (stored && stored.startsWith(`${folder}/`)) return stored;
  const destination = `${folder}/${stored ? stored.slice(stored.lastIndexOf("/") + 1) : profileNoteName(language)}`;
  if (stored && port.exists(stored) && !port.exists(destination)) await port.rename(stored, destination);
  paths[identity] = destination;
  await port.save();
  return destination;
}
