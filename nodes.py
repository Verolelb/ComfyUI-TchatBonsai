class TchatBonsaiPrompt:
    """Receives the prompt written by the Tchat Bonsai chat panel."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("prompt",)
    FUNCTION = "emit"
    CATEGORY = "Tchat Bonsai"
    DESCRIPTION = "Prompt sent from the Tchat Bonsai chat panel. The chat's RUN button fills this widget and queues the workflow."

    def emit(self, prompt):
        return (prompt,)


NODE_CLASS_MAPPINGS = {
    "TchatBonsaiPrompt": TchatBonsaiPrompt,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "TchatBonsaiPrompt": "Tchat Bonsai Prompt",
}
