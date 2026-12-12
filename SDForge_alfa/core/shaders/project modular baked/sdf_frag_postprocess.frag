#version 330 core

uniform bool u_outputLinear;
uniform sampler2D u_inputColor;

layout(location = 0) out vec4 out_Color;

vec3 ACESFilm(vec3 x)
{
    const float a = 2.51;
    const float b = 0.03;
    const float c = 2.43;
    const float d = 0.59;
    const float e = 0.14;
    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), 0.0, 1.0);
}

vec3 ACESFilmToneMap(vec3 c)
{
    c = max(c, vec3(0.0));
    float peak = max(max(c.r, c.g), c.b);
    if (peak <= 1e-5) return ACESFilm(c);

    vec3 chroma = c / peak;
    float mappedPeak = ACESFilm(vec3(peak)).r;
    float desat = smoothstep(1.0, 8.0, peak) * 0.85;
    return clamp(mix(chroma * mappedPeak, vec3(mappedPeak), desat), 0.0, 1.0);
}

vec3 linearToSRGB(vec3 c)
{
    return pow(clamp(c, 0.0, 1.0), vec3(1.0 / 2.2));
}

vec3 extractBright(vec3 c, float threshold, float knee)
{
    float peak = max(max(c.r, c.g), c.b);
    float soft = clamp(peak - threshold + knee, 0.0, 2.0 * knee);
    soft = (soft * soft) / (4.0 * knee + 1e-5);
    float contrib = max(soft, peak - threshold) / max(peak, 1e-5);
    return c * contrib;
}

vec3 computeLocalGlow(vec2 uv, vec2 texelSize)
{
    const int SAMPLES = 16;
    const float GOLDEN_ANGLE = 2.39996323;
    const float RADIUS = 14.0; // радиус в пикселях

    // Небольшой случайный поворот на пиксель убирает «кольца»
    float angleOffset = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453) * 6.2831853;

    vec3 glow = vec3(0.0);
    float totalWeight = 0.0;

    for (int i = 0; i < SAMPLES; ++i)
    {
        float t = (float(i) + 0.5) / float(SAMPLES);
        float r = sqrt(t) * RADIUS;
        float theta = float(i) * GOLDEN_ANGLE + angleOffset;

        vec2 offset = vec2(cos(theta), sin(theta)) * r * texelSize;
        vec3 s = texture(u_inputColor, uv + offset).rgb;

        float w = exp(-t * 3.0); // плавное затухание к краям
        glow += extractBright(s, 1.0, 0.5) * w;
        totalWeight += w;
    }

    return glow / max(totalWeight, 1e-5);
}

vec3 cleanChannel(vec3 c) {
    c.r = isnan(c.r) || isinf(c.r) ? 0.0 : c.r;
    c.g = isnan(c.g) || isinf(c.g) ? 0.0 : c.g;
    c.b = isnan(c.b) || isinf(c.b) ? 0.0 : c.b;
    return max(c, vec3(0.0));
}

void main()
{
    ivec2 px = ivec2(gl_FragCoord.xy);
    vec4 src = texelFetch(u_inputColor, px, 0);
    vec2 uv = gl_FragCoord.xy / vec2(textureSize(u_inputColor, 0));
    vec3 color = cleanChannel(src.rgb);

    color += computeLocalGlow(uv, 1.0 / vec2(textureSize(u_inputColor, 0))) * 0.6;

    if (!u_outputLinear)
    {
        color = ACESFilmToneMap(color);
        // color = linearToSRGB(color); // убрать, если включён GL_FRAMEBUFFER_SRGB(надо проверить, что в настройках OpenGL включено)

        float dith = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453);
        color = clamp(color + (dith - 0.5) * (1.5 / 255.0), 0.0, 1.0);
    }

    out_Color = vec4(color, src.a);
}