/**
 * Open LM Studio MCP sessions independently so one denied or unavailable server
 * cannot prevent the selected model from answering.
 */
export async function openAvailablePluginSessions(client, integrationIds) {
  const available = [];
  const unavailable = [];

  for (const pluginId of Array.isArray(integrationIds) ? integrationIds : []) {
    try {
      const session = await client.plugins.pluginTools(pluginId);
      available.push({ pluginId, session });
    } catch (error) {
      unavailable.push({ pluginId, error });
    }
  }

  return { available, unavailable };
}
