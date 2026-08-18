//!HOOK OUTPUT
//!BIND HOOKED
//!DESC Luminous Risograph ink plates

// A deterministic screen-print treatment for flat vector artwork. The color
// plates drift by fractions of a final-output pixel while the black key plate
// remains registered. Texture is derived only from output coordinates, so it
// stays attached to the image instead of crawling from frame to frame.

float riso_hash(vec2 p)
{
    vec3 p3 = fract(vec3(p.xyx) * 0.1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return fract((p3.x + p3.y) * p3.z);
}

float riso_noise(vec2 p)
{
    vec2 cell = floor(p);
    vec2 f = fract(p);
    f = f * f * (3.0 - 2.0 * f);

    float a = riso_hash(cell);
    float b = riso_hash(cell + vec2(1.0, 0.0));
    float c = riso_hash(cell + vec2(0.0, 1.0));
    float d = riso_hash(cell + vec2(1.0, 1.0));
    return mix(mix(a, b, f.x), mix(c, d, f.x), f.y);
}

float riso_max3(vec3 value)
{
    return max(value.r, max(value.g, value.b));
}

float riso_key(vec2 position)
{
    vec3 value = HOOKED_tex(position).rgb;
    return 1.0 - smoothstep(0.035, 0.145, riso_max3(value));
}

vec4 hook()
{
    vec2 position = HOOKED_pos;
    vec2 pixel = HOOKED_pt;
    vec4 center = HOOKED_tex(position);

    // A slow, deterministic breath changes only plate registration. The two
    // incommensurate waves avoid a mechanical loop while keeping movement far
    // below a full pixel, so the black drawing itself never wobbles.
    float phase = float(frame);
    float breath = sin(phase * 0.0785398163) * 0.11
                 + sin(phase * 0.0314159265 + 1.7) * 0.035;

    // Fractional offsets mimic independently registered red, green, and blue
    // ink plates. At 4K these are visible at hard edges without looking like a
    // generic chromatic-aberration effect.
    vec3 ink;
    ink.r = HOOKED_tex(position + pixel * vec2( 0.70 + breath, -0.25)).r;
    ink.g = HOOKED_tex(position + pixel * vec2(-0.45,  0.55 - breath * 0.7)).g;
    ink.b = HOOKED_tex(position + pixel * vec2( 0.20 - breath * 0.5, -0.70)).b;

    // Give the small source palette a fluorescent-print response while
    // retaining its original relationships.
    float luminance = dot(ink, vec3(0.2126, 0.7152, 0.0722));
    ink = mix(vec3(luminance), ink, 1.075);
    ink = smoothstep(vec3(-0.018), vec3(1.018), ink);

    vec2 output_pixel = position * HOOKED_size;
    float pigment = riso_noise(output_pixel / 7.0) - 0.5;
    float tooth = riso_hash(floor(output_pixel)) - 0.5;
    float fibers = sin(output_pixel.y * 0.115 + riso_noise(output_pixel / 31.0) * 6.2831853);

    // Paper tooth mostly lifts tiny flecks out of the ink instead of adding
    // symmetric video noise. The modulation is deliberately low amplitude so
    // YouTube compression sees texture, not a moving noise floor.
    float dropout = max(0.0, pigment * 0.026 + tooth * 0.010 + fibers * 0.003);
    vec3 paper = vec3(1.000, 0.982, 0.925);
    ink = mix(ink, paper, dropout);

    // Preserve a stable black key plate and give it a restrained amount of
    // ink spread. This keeps faces and outlines readable while color plates
    // remain visibly imperfect.
    float key_center = riso_key(position);
    float key_near = max(
        max(riso_key(position + pixel * vec2( 0.85, 0.0)),
            riso_key(position + pixel * vec2(-0.85, 0.0))),
        max(riso_key(position + pixel * vec2(0.0,  0.85)),
            riso_key(position + pixel * vec2(0.0, -0.85)))
    );
    float key = clamp(key_center + max(0.0, key_near - key_center) * 0.18, 0.0, 1.0);
    ink = mix(ink, vec3(0.004, 0.003, 0.006), key);

    // Warm only nearly neutral highlights, suggesting unprinted stock beneath
    // white areas without tinting the cyan sky or fluorescent green field.
    float neutral = 1.0 - smoothstep(0.025, 0.100,
        max(abs(center.r - center.g), max(abs(center.g - center.b), abs(center.b - center.r))));
    float white_ink = smoothstep(0.72, 0.96, min(center.r, min(center.g, center.b))) * neutral;
    ink = mix(ink, paper, white_ink * 0.055);

    return vec4(clamp(ink, 0.0, 1.0), center.a);
}
