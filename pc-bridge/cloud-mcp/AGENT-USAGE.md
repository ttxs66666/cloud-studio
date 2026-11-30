# Using the connected Windows PC

Use the local-pc tools for requests about a user's computer. A work tool with an omitted directory uses the selected PC's project folder. An absolute Windows path refers to that PC.

- One registered PC is chosen automatically on first use if online. With several registered PCs, including offline ones, use `pc_list_devices`. Choose an unambiguous PC named by the user, or ask which one they mean. Call `pc_connect` once with its ID. The selection belongs to this conversation. Report when the selected PC is unavailable.
- Existing local permission and authenticator settings govern each PC. If a code is required, use `pc_connect` with the user's code. Inspect the connection before retrying an uncertain authorization. Only use `pc_end_control` when the user asks to end control or require verification again.
- Work tools are `pc_list_directory`, `pc_glob`, `pc_grep`, `pc_read`, `pc_write`, `pc_edit` and `pc_shell`. Read the file before overwriting or editing it. A conflict requires reading the current version. Shell returns output and exit status, or a task reference for continuing a long job. Inspect truncation and error fields.
- Use `pc_send_to_pc` to copy from server_path to windows_path and `pc_fetch_from_pc` for the reverse direction. Both support lists of files or directories. Inspect each result. A lost reply after a write may leave the outcome unknown.
- For GUI work, `pc_desktop` observes and operates a window through the local connector. It requires desktop access enabled by the person at the computer. Release the desktop when finished. Active VPNs, proxies, network adapters and the user's access channel must stay available.
