"""Fast local prompt dice for H3 T2V batches (no external LLM call required)."""

import secrets

SCENES = [
    ("glass koi library", "a clear glass koi swimming through a flooded midnight library between floating books"),
    ("cloud railway", "a scarlet vintage train crossing narrow rails above a sunrise sea of clouds"),
    ("moss robot garden", "a tiny moss-covered service robot tending a luminous flower in a ruined city garden"),
    ("origami migration", "hundreds of paper cranes lifting from a desk and flowing out through an apartment window"),
    ("subway jellyfish", "translucent jellyfish floating through an empty neon subway carriage"),
    ("moon repair shop", "a rooftop mechanic carefully tightening a glowing bolt on a crescent moon"),
    ("coral cathedral", "a sea turtle gliding through a vast coral cathedral under shafts of tropical sunlight"),
    ("pocket storm", "a miniature thunderstorm spinning inside a transparent teacup on a quiet cafe table"),
    ("whale city", "a giant blue whale swimming calmly between humid summer skyscrapers"),
    ("crystal drummer", "a lone drummer playing inside a blue crystal cave where every beat becomes a ring of light"),
    ("lantern fox", "a red fox carrying a paper lantern through an autumn forest at blue hour"),
    ("cosmic laundromat", "transparent washing machines tumbling miniature galaxies inside a laundromat floating in space"),
    ("ice cream moon", "a tiny ice-cream truck leaving pastel sprinkles across the surface of the moon"),
    ("piano river", "a black grand piano floating down a misty forest river while its keys play themselves"),
    ("copper cloud factory", "workers in yellow raincoats rolling a newly pressed cloud from a copper mountain factory"),
    ("forest tram", "a small red tram moving through a giant bioluminescent mushroom forest at night"),
]

EVENTS = [
    "A hidden detail awakens and releases a slow spiral of colored light into the space.",
    "A gentle wind reverses direction, making the whole environment move in a new synchronized pattern.",
    "The subject discovers a small impossible doorway and pauses as warm light spills through it.",
    "A flock of tiny glowing creatures gathers, circles once, and forms a clean luminous final shape.",
    "The scene briefly transforms from day to night, then settles into a rich, readable final composition.",
    "One physical action creates ripples that travel outward and change the distant world.",
    "The camera reveals a surprising scale shift: a miniature object is part of a much larger landscape.",
]

CAMERAS = [
    "The camera makes a slow arc shot with small amplitude around the subject.",
    "The camera tracks alongside at a measured speed, keeping the subject centered in frame.",
    "The camera pushes in with small amplitude at slow speed toward the new detail.",
    "The camera cranes upward slowly, revealing the wider environment at the end.",
    "A low tracking shot moves forward smoothly through foreground texture toward the subject.",
]

SOUNDS = [
    "Soft environmental ambience continues with light wind, subtle water movement, and synchronized delicate impacts.",
    "A quiet room-tone bed is joined by fabric rustle, tiny mechanical clicks, and one clear chime.",
    "Airy wind, distant birds, and gentle footsteps or surface contact follow the visible action.",
    "Low electrical hum, soft particle fizz, and a brief resonant swell accompany the transformation.",
]

MUSIC = [
    "Celesta and soft bowed vibraphone at a slow tempo, fading gently at the final image.",
    "Warm analog synthesizer pulses with sparse piano notes at a moderate tempo.",
    "Plucked strings and a restrained bass line, with a small rise in volume near the end.",
    "Airy sustained strings with occasional glassy bell tones, gradually brightening.",
]


def make_prompt(duration: float) -> dict:
    title, scene = secrets.choice(SCENES)
    event, camera = secrets.choice(EVENTS), secrets.choice(CAMERAS)
    prompt = (
        f"integrated_multimodal_description: [Shot 1] Cinematic, richly detailed, {scene}. "
        f"{event} {camera} The action remains physically coherent and resolves by the {duration:.2f}-second end point.\n\n"
        f"overall_soundscape: {secrets.choice(SOUNDS)}\n\n"
        f"non_diegetic_music: {secrets.choice(MUSIC)}"
    )
    return {"title": title, "prompt": prompt}
