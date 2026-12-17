#version 330 
precision highp float;
precision highp sampler2DArray;

// =====================================================================
// I/O + BASE MATH
// =====================================================================
in vec2 v_uv;

// MRT Outputs (location 0 = fragColor/background, 1-6 = G-Buffer)
layout(location = 0) out vec4 out_Color;              // rgb = background / accumulatedColor, a = alpha
layout(location = 1) out vec4 out_HitPos_T;           // xyz = hitPos (world), w = hitT
layout(location = 2) out vec4 out_BounceState;        // x = persistentConeRadius, y = insideMaxLen, z = isInside, w = pathAcc (prevT)
layout(location = 3) out vec4 out_GeomNormal;         // xyz = geomNormal, w = hitAlpha (0/1)
layout(location = 4) out vec4 out_RayDir_NodeId;      // xyz = rayDir, w = float(hitNodeId) / -1
layout(location = 5) out vec4 out_RayOrigin_MatId;    // xyz = rayOrigin, w = float(materialId) / -1
layout(location = 6) out vec4 out_Albedo;             // xyz = albedo (tex+hue), w = 0 (свободно)
layout(location = 7) out vec4 out_Throughput;         // xyz = throughput, w = 0 (свободно)

const float PI = 3.14159265358979323846;

// =====================================================================
// HEIGHT MAP
// =====================================================================
const float depthOffset = 0.5;
const float blendSharpness = 8.0;

// =====================================================================
// SKY / ATMOSPHERE
// =====================================================================
// Constants
const float SKY_TAU                 = 0.3;
const float SKY_CHROMA              = 2.0;
const float SKY_TWILIGHT_DEG        = 14.0;
const float SKY_HORIZON_GAIN        = 0.35;
const float SKY_STAR_DENSITY        = 0.07;
const float SKY_STAR_GAIN           = 7.0;
const float SKY_STAR_AMBIENT        = 0.02;
const float SKY_SUN_GLOW            = 0.02;
const float SKY_SUN_GLOW_INNER      = 0.010;
const float SKY_SUN_DISC_EXPOSURE   = 10.0;
const float SKY_HAZE_DENSITY        = 0.02;
const float SKY_HG_G                = 0.6;
const float SKY_GROUND_BOUNCE       = 0.25;
const float SKY_VIS_DIST_SUN        = 30.0;
const float SKY_VIS_DIST_RING       = 12.0;
const float SKY_CONE_RING           = 0.20;
const int   SKY_SUN_MULTI_MIN_RAYS  = 6;
const float SKY_SUN_TRIANGLE_RADIUS = 0.6;
const float SKY_AMBIENT_SCALE       = 2.0;
const float SKY_RING_SOFT_ANGLE     = 0.15;
const float SKY_SHADOW_SOFTNESS     = 0.5;
const int   SKY_RAY_MAX             = 12;

// skyRadianceEx magic numbers
const float SUN_SCALE_FACTOR        = 3.0;
const float INNER_GLOW_WEIGHT       = 0.6;
const float OUTER_GLOW_WEIGHT       = 0.1;
const float HORIZON_FADE_LOW        = 0.6;
const float HORIZON_FADE_HIGH       = 0.15;
const float NIGHT_LUM_LOW           = 0.015;
const float NIGHT_LUM_HIGH          = 0.15;
const float DISC_FADE_WIDTH         = 0.0005;
const float STAR_VIS_FADE           = 0.06;
const float AMBIENT_NIGHT_FADE_LOW  = 0.1;
const float AMBIENT_NIGHT_FADE_HIGH = 0.2;
const float LOW_SUN_K_MIN           = 0.08;
const float LOW_SUN_K_MAX           = 0.45;
const float ILLUM_DESAT_EXP         = 0.35;
const float ANTI_SOLAR_DIM_POWER    = 2.0;
const float ANTI_SOLAR_DIM_MIN      = 0.3;
const float STAR_ATTEN_EXP          = 0.5;
const float GROUND_SUN_CONTRIB      = 0.5;

// Uniforms
uniform float u_skySunAzimuthDeg;
uniform float u_skySunElevationDeg;
uniform float u_skyAirDensity;
uniform vec3  u_ambientLightColor;
uniform float u_ambientLightIntensity;
uniform float u_skySunAngRadius;
uniform float u_LightPowerScale;
uniform int   u_showFloor;
uniform int   u_transparentBackground;
uniform float u_time;

// =====================================================================
// OPERATIONS
// =====================================================================
#define OPERATION_SUBTYPE_UNION 0
#define OPERATION_SUBTYPE_SUBTRACT 1
#define OPERATION_SUBTYPE_INTERSECT 2
#define OPERATION_SUBTYPE_SMOOTH_UNION 3
#define OPERATION_SUBTYPE_SMOOTH_SUBTRACT 4
#define OPERATION_SUBTYPE_SMOOTH_INTERSECT 5
#define OPERATION_SUBTYPE_CHAMBER_UNION 6
#define OPERATION_SUBTYPE_CHAMBER_SUBTRACT 7
#define OPERATION_SUBTYPE_CHAMBER_INTERSECT 8
#define OPERATION_SUBTYPE_ROUND 9
#define OPERATION_SUBTYPE_SHELL 10

// =====================================================================
// NODES / TBP / SCENE
// =====================================================================
// Struct Node (used in uniforms below)
struct Node
{
    int operationType;
    int figureType;
    vec2 params;
};

// Constants (texture buffer offsets)
#define NODES_MAX_LENGTH 128
#define NODE_ID_SHIFT_OPERATION_ARGUMENT_A_REGISTER_ID 0
#define NODE_ID_SHIFT_OPERATION_ARGUMENT_B_REGISTER_ID 0
#define NODE_ID_SHIFT_OPERATION_ARGUMENT_C 0
#define NODE_ID_SHIFT_OPERATION_ARGUMENT_D 0
#define NODE_ID_SHIFT_ALBEDO_AND_MATERIAL 1
#define NODE_ID_SHIFT_TRANSLATION_AND_REGISTER_ID 2
#define NODE_ID_SHIFT_ROTATION 3
#define NODE_ID_SHIFT_ELONGATION_AND_SCALE 4
#define NODE_ID_SHIFT_TEXTURES_ID 5
#define NODE_ID_SHIFT_REPEAT 6

// Uniforms
uniform int u_nodesCount;
uniform Node u_nodes[NODES_MAX_LENGTH];
uniform sampler2D u_TBP;
uniform int u_TBPWidth;

// =====================================================================
// TEXTURES
// =====================================================================
uniform highp sampler2DArray u_textures;

// =====================================================================
// CAMERA
// =====================================================================
uniform vec2 u_resolution;
uniform vec3 u_camPos;
uniform vec3 u_camRot;
uniform float u_fovYDeg;

// =====================================================================
// SAMPLING / OUTPUT
// =====================================================================
uniform int   u_sampleSeed;
uniform int   u_sampleCount;
uniform bool  u_fastMode;

// =====================================================================
// NODE_* MACROS
// =====================================================================
// Texture Buffer access macros
#define NODE_OPERATION_ARGUMENT_A_REGISTER_ID(paramsStart) int(texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_OPERATION_ARGUMENT_A_REGISTER_ID, u_TBPWidth), 0).x)
#define NODE_OPERATION_ARGUMENT_A(paramsStart) readRegister(NODE_OPERATION_ARGUMENT_A_REGISTER_ID(paramsStart))

#define NODE_OPERATION_ARGUMENT_B_REGISTER_ID(paramsStart) int(texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_OPERATION_ARGUMENT_B_REGISTER_ID, u_TBPWidth), 0).y)
#define NODE_OPERATION_ARGUMENT_B(paramsStart) readRegister(NODE_OPERATION_ARGUMENT_B_REGISTER_ID(paramsStart))

#define NODE_OPERATION_ARGUMENT_C(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_OPERATION_ARGUMENT_C, u_TBPWidth), 0).z

#define NODE_OPERATION_ARGUMENT_D(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_OPERATION_ARGUMENT_D, u_TBPWidth), 0).w

#define NODE_ALBEDO(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ALBEDO_AND_MATERIAL, u_TBPWidth), 0).rgb
#define NODE_MATERIAL_ID(paramsStart) int(texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ALBEDO_AND_MATERIAL, u_TBPWidth), 0).w)

#define NODE_TRANSLATION(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_TRANSLATION_AND_REGISTER_ID, u_TBPWidth), 0).xyz
#define NODE_REGISTER_ID(paramsStart) int(texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_TRANSLATION_AND_REGISTER_ID, u_TBPWidth), 0).w)

#define NODE_ROTATION(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ROTATION, u_TBPWidth), 0).xyz

#define NODE_ELONGATION(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ELONGATION_AND_SCALE, u_TBPWidth), 0).xyz
#define NODE_SCALE(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ELONGATION_AND_SCALE, u_TBPWidth), 0).w

#define NODE_TEXTURES_ID(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_TEXTURES_ID, u_TBPWidth), 0).xyz

#define NODE_REPEAT(paramsStart) texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_REPEAT, u_TBPWidth), 0)

// =====================================================================
// RUNTIME GLOBALS
// =====================================================================
vec3  gSunDir;
vec3  gSkyBeta;
vec3  gSunTrans;
float gSkyDay;

vec2 reg0, reg1, reg2, reg3, reg4, reg5, reg6, reg7;
// Узел, чья карта высот накладывается на итоговое расстояние CSG (см. applyNodeHeight).
int gHeightNode;

// =====================================================================
// LOW-LEVEL UTILS
// =====================================================================
float rand(vec2 p2)
{
    vec3 p3  = fract(vec3(p2.xyx) * .1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return fract((p3.x + p3.y) * p3.z);
}

mat2 rotate(float angle) {
    float s = sin(angle);
    float c = cos(angle);
    return mat2(c, -s, s, c);
}

ivec2 indexToCoords(int index, int width)
{
    int x = index % width;
    int y = index / width;
    return ivec2(x, y);
}

// =====================================================================
// REGISTER SYSTEM
// =====================================================================
void writeRegister(int id, vec2 val) {
    if (id == 0) reg0 = val;
    else if (id == 1) reg1 = val;
    else if (id == 2) reg2 = val;
    else if (id == 3) reg3 = val;
    else if (id == 4) reg4 = val;
    else if (id == 5) reg5 = val;
    else if (id == 6) reg6 = val;
    else if (id == 7) reg7 = val;
}

vec2 readRegister(int id) {
    if (id == 0) return reg0;
    if (id == 1) return reg1;
    if (id == 2) return reg2;
    if (id == 3) return reg3;
    if (id == 4) return reg4;
    if (id == 5) return reg5;
    if (id == 6) return reg6;
    if (id == 7) return reg7;
    return vec2(0.0);
}

void initRegisters()
{
    const float FAR_DIST = 1e20;
    vec2 emptyVal = vec2(FAR_DIST, -1.0);
    reg0 = emptyVal; reg1 = emptyVal; reg2 = emptyVal; reg3 = emptyVal;
    reg4 = emptyVal; reg5 = emptyVal; reg6 = emptyVal; reg7 = emptyVal;
    gHeightNode = -1;
}

// =====================================================================
// GEOMETRY TRANSFORMS
// =====================================================================
vec3 rotate3D(vec3 p, vec3 angles) {
    p.yz = rotate(angles.x) * p.yz;
    p.xz = rotate(angles.y) * p.xz;
    p.xy = rotate(angles.z) * p.xy;
    return p;
}

vec3 inverseRotate3D(vec3 p, vec3 angles) {
    p.xy = rotate(-angles.z) * p.xy;
    p.xz = rotate(-angles.y) * p.xz;
    p.yz = rotate(-angles.x) * p.yz;
    return p;
}

// =====================================================================
// REPEAT
// =====================================================================
// rep = NODE_REPEAT(paramsStart) = (nx, ny, nz, w): w == 0 — повтор выключен,
// w > 0 — линейный шаг, w < 0 — кольцо вокруг локальной оси Y (|w| — радиус
// копий и шаг); n: 0 — ось выключена, -1 — бесконечно, N — ровно N копий
// (в кольце x — число секторов по кругу, z — число колец наружу).
// q — точка в повёрнутых осях фигуры, до деления на scale.

// Копии по оси: N штук с шагом spacing, симметрично вокруг нуля.
float repeatAxis(float v, float n, float spacing) {
    if (n == 0.0) return v;
    if (n < 0.0) return v - spacing * floor(v / spacing + 0.5);
    float k = clamp(floor(v / spacing + n * 0.5), 0.0, n - 1.0);
    return v - (k - (n - 1.0) * 0.5) * spacing;
}

// Радиус ближайшего кольца: кольца идут наружу с шагом m, первое — на m/2, без копий в центре.
float repeatRingRadius(float r, float n, float m) {
    if (n == 0.0) return 0.5 * m;
    float k = max(floor(r / m), 0.0);
    if (n > 0.0) k = min(k, n - 1.0);
    return m * (0.5 + k);
}

vec3 applyRepeat(vec3 q, vec4 rep) {
    float m = abs(rep.w);
    if (rep.w > 0.0) {
        q.x = repeatAxis(q.x, rep.x, m);
        q.y = repeatAxis(q.y, rep.y, m);
        q.z = repeatAxis(q.z, rep.z, m);
    } else {
        float r = length(q.xz);
        float ringR = repeatRingRadius(r, rep.z, m);
        if (rep.x < 0.0) {
            q.x = r - ringR;
            q.z = 0.0;
        } else if (rep.x > 0.0) {
            float sector = 6.2831853 / rep.x;
            float a = atan(q.z, q.x);
            a -= sector * floor(a / sector + 0.5);
            q.x = r * cos(a) - ringR;
            q.z = r * sin(a);
        } else {
            q.x -= ringR;
        }
        q.y = repeatAxis(q.y, rep.y, m);
    }
    return q;
}

// Мировая точка, приведённая к своей копии, — для текстурных сэмплов.
vec3 repeatWorldPoint(vec3 worldPoint, int paramsStart) {
    vec4 rep = NODE_REPEAT(paramsStart);
    if (rep.w == 0.0) return worldPoint;
    vec3 t = NODE_TRANSLATION(paramsStart);
    vec3 r = NODE_ROTATION(paramsStart);
    vec3 q = inverseRotate3D(worldPoint - t, r);
    if (rep.w < 0.0 && rep.x < 0.0) {
        // Полный оборот — единое тело вращения: текстура ложится на все кольца
        // по реальной позиции, без свёртки по углу и радиусу; повтор по Y сохраняется.
        q.y = repeatAxis(q.y, rep.y, abs(rep.w));
    } else {
        q = applyRepeat(q, rep);
    }
    return t + rotate3D(q, r);
}

// Угол копии для точки: кратный сектору поворот вокруг локальной Y; 0, если поворота нет.
float repeatSectorAngle(vec3 worldPoint, int paramsStart) {
    vec4 rep = NODE_REPEAT(paramsStart);
    if (rep.w >= 0.0 || rep.x <= 0.0) return 0.0;
    vec3 q = inverseRotate3D(worldPoint - NODE_TRANSLATION(paramsStart), NODE_ROTATION(paramsStart));
    float sector = 6.2831853 / rep.x;
    return sector * floor(atan(q.z, q.x) / sector + 0.5);
}

// Поворот нормали на угол копии: angle > 0 — привести к копии, angle < 0 — вернуть в мир.
vec3 repeatRotateNormal(vec3 worldNormal, int paramsStart, float angle) {
    if (angle == 0.0) return worldNormal;
    vec3 r = NODE_ROTATION(paramsStart);
    vec3 n = inverseRotate3D(worldNormal, r);
    n.xz = vec2(n.x * cos(angle) + n.z * sin(angle), -n.x * sin(angle) + n.z * cos(angle));
    return rotate3D(n, r);
}

// =====================================================================
// NODE DATA ACCESS
// =====================================================================
void getNodeElongationAndScale(int paramsStart, out vec3 elongation, out float scale) 
{
    vec4 elongationScaleData = texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ELONGATION_AND_SCALE, u_TBPWidth), 0);
    elongation = elongationScaleData.xyz;
    scale = elongationScaleData.w;
}

void getNodeAlbedoAndMaterialId(int paramsStart, out vec3 albedo, out int materialId) 
{
    vec4 albedoMaterialData = texelFetch(u_TBP, indexToCoords(paramsStart + NODE_ID_SHIFT_ALBEDO_AND_MATERIAL, u_TBPWidth), 0);
    albedo = albedoMaterialData.rgb;
    materialId = int(albedoMaterialData.w);
}

ivec2 getTextureInfo(int paramsStart, int texType)
{
    vec3 IDInfo = NODE_TEXTURES_ID(paramsStart);
    int texID;
    float rawData;
    int texParamsIdx;
    if(texType == 0)  rawData = IDInfo.x; // Альбедо
    if(texType == 1)  rawData = IDInfo.y; // Карта нормалей
    if(texType == 2)  rawData = IDInfo.z; // Карта высот
    if (rawData >= 0.0) 
    {
        texID = int(mod(rawData, 100.0));
        texParamsIdx = int(floor(rawData / 100.0));
    } 
    else 
    {
        texID = -1;
        texParamsIdx = -1;
    }
    return ivec2(texID, texParamsIdx);
}

bool loadNodeHeightMapParams(
    int paramsStart,
    out int heightMapTexID,
    out vec2 heightMapOffset,
    out float heightMapRotation,
    out vec2 heightMapOriginalSize,
    out float heightMapTilingScale,
    out float heightMapDepthScale
) 
{
    ivec2 heightMapInfo = getTextureInfo(paramsStart, 2);
    heightMapTexID = heightMapInfo.x;
    if (heightMapTexID == -1) {
        return false;
    }

    int heightMapParamsIdx = heightMapInfo.y;
    vec3 heightMapParams = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + heightMapParamsIdx * 2, u_TBPWidth), 0).xyz;
    vec4 heightMapSizeScale = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + heightMapParamsIdx * 2 + 1, u_TBPWidth), 0).xyzw;

    heightMapOffset = heightMapParams.xy;
    heightMapRotation = heightMapParams.z;
    heightMapOriginalSize = heightMapSizeScale.xy;
    heightMapTilingScale = heightMapSizeScale.z;
    heightMapDepthScale = heightMapSizeScale.w;
    return true;
}

bool loadNodeTextureParams(
    int paramsStart,
    out int albedoTexID,
    out vec2 texOffset,
    out float texRotation,
    out vec2 texOriginalSize,
    out float texTilingScale
) {
    ivec2 texInfo = getTextureInfo(paramsStart, 0);
    albedoTexID = texInfo.x;

    if (albedoTexID == -1) {
        return false;
    }

    int texParamsIdx = texInfo.y;
    vec3 texParams = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + texParamsIdx * 2, u_TBPWidth), 0).xyz;
    vec3 texSizeScale = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + texParamsIdx * 2 + 1, u_TBPWidth), 0).xyz;

    texOffset = texParams.xy;
    texRotation = texParams.z;
    texOriginalSize = texSizeScale.xy;
    texTilingScale = texSizeScale.z;

    return true;
}

vec3 getTriplanarWeights(vec3 normal, float sharpness) {
    vec3 w = pow(abs(normal), vec3(sharpness));
    return w / (w.x + w.y + w.z);
}

vec2 calculateUV(
    sampler2DArray texArray,
    vec2 localPos2D, 
    vec2 origTexSize, 
    vec2 texOffset, 
    float texRotation, 
    float tilingScale
) {
    vec2 pos = localPos2D * tilingScale;
    pos = rotate(-texRotation) * pos - texOffset;
    vec2 wrappedUV = fract(pos);
    vec2 arraySize = vec2(textureSize(texArray, 0).xy);
    vec2 atlasScale = origTexSize / arraySize;
    return wrappedUV * atlasScale; 
}

vec3 triplanarColor(sampler2DArray texArray, float layerIndex,
                    vec3 worldPos, vec3 worldNormal,
                    vec2 origTexSize, vec2 texOffset,
                    float texRotation, float tilingScale,
                    vec3 objOffset, vec3 objRotation, float sharpness) {
    vec3 localNormal = inverseRotate3D(worldNormal, objRotation);
    vec3 localPos = inverseRotate3D(worldPos - objOffset, objRotation);
    vec3 blendWeights = getTriplanarWeights(localNormal, sharpness);

    vec2 uvX = calculateUV(texArray, localPos.zy, origTexSize, texOffset, texRotation, tilingScale);
    vec2 uvY = calculateUV(texArray, localPos.xz, origTexSize, texOffset, texRotation, tilingScale);
    vec2 uvZ = calculateUV(texArray, localPos.xy, origTexSize, texOffset, texRotation, tilingScale);

    vec3 colX = textureLod(texArray, vec3(uvX, layerIndex), 0.0).rgb;
    vec3 colY = textureLod(texArray, vec3(uvY, layerIndex), 0.0).rgb;
    vec3 colZ = textureLod(texArray, vec3(uvZ, layerIndex), 0.0).rgb;

    return colX * blendWeights.x + colY * blendWeights.y + colZ * blendWeights.z;
}

// =====================================================================
// MATH OPS
// =====================================================================
float smin(float a, float b, float k) {
    float h = clamp(0.5 + 0.5 * (b - a) / k, 0.0, 1.0);
    return mix(b, a, h) - k * h * (1.0 - h);
}

float smax(float a, float b, float k) {
    float h = clamp(0.5 - 0.5 * (b - a) / k, 0.0, 1.0);
    return mix(b, a, h) + k * h * (1.0 - h);
}

float triplanarHeight(sampler2DArray texArray, float layerIndex,
                      vec3 worldPos, vec3 worldNormal,
                      vec2 origTexSize, vec2 texOffset,
                      float texRotation, float tilingScale,
                      vec3 objOffset, vec3 objRotation,
                      float sharpness, float depthScale, float depthOffset) {
    vec3 localNormal = inverseRotate3D(worldNormal, objRotation);
    vec3 localPos = inverseRotate3D(worldPos - objOffset, objRotation);
    vec3 blendWeights = getTriplanarWeights(localNormal, sharpness);

    vec2 uvX = calculateUV(texArray, localPos.zy, origTexSize, texOffset, texRotation, tilingScale);
    vec2 uvY = calculateUV(texArray, localPos.xz, origTexSize, texOffset, texRotation, tilingScale);
    vec2 uvZ = calculateUV(texArray, localPos.xy, origTexSize, texOffset, texRotation, tilingScale);

    float hX = textureLod(texArray, vec3(uvX, layerIndex), 0.0).r;
    float hY = textureLod(texArray, vec3(uvY, layerIndex), 0.0).r;
    float hZ = textureLod(texArray, vec3(uvZ, layerIndex), 0.0).r;

    float finalHeight = hX * blendWeights.x + hY * blendWeights.y + hZ * blendWeights.z;
    return (finalHeight - depthOffset) * depthScale;
}

// =====================================================================
// COLOR SPACE HELPERS
// =====================================================================
vec3 rgb2hsv(vec3 c) {
    vec4 K = vec4(0.0, -1.0 / 3.0, 2.0 / 3.0, -1.0);
    vec4 p = mix(vec4(c.bg, K.wz), vec4(c.gb, K.xy), step(c.b, c.g));
    vec4 q = mix(vec4(p.xyw, c.r), vec4(c.r, p.yzx), step(p.x, c.r));
    float d = q.x - min(q.w, q.y);
    float e = 1.0e-10;
    return vec3(abs(q.z + (q.w - q.y) / (6.0 * d + e)), d / (q.x + e), q.x);
}

vec3 hsv2rgb(vec3 c) {
    vec4 K = vec4(1.0, 2.0 / 3.0, 1.0 / 3.0, 3.0);
    vec3 p = abs(fract(c.xxx + K.xyz) * 6.0 - K.www);
    return c.z * mix(K.xxx, clamp(p - K.xxx, 0.0, 1.0), c.y);
}

vec3 ApplyHueOrColorize(vec3 texColor, vec3 targetColor) {
    vec3 hsvTex = rgb2hsv(texColor);
    vec3 hsvTarget = rgb2hsv(targetColor);

    float isColorMask = smoothstep(0.05, 0.15, hsvTex.y);

    vec3 shiftedHSV = hsvTex;
    shiftedHSV.x = fract(shiftedHSV.x + hsvTarget.x * hsvTarget.y);
    shiftedHSV.y *= 0.5 + 0.5 * hsvTarget.y;
    shiftedHSV.z *= hsvTarget.z;
    vec3 shiftedRGB = hsv2rgb(shiftedHSV);

    vec3 colorizedHSV = vec3(hsvTarget.x, hsvTarget.y, hsvTex.z);
    vec3 colorizedRGB = hsv2rgb(colorizedHSV);

    return mix(colorizedRGB, shiftedRGB, isColorMask);
}

// =====================================================================
// FORWARD DECL
// =====================================================================
float evalSDF(vec3 p, int sdfType, int paramsStart);

// =====================================================================
// BASE NORMALS
// =====================================================================
vec3 calcNormalBase(vec3 p, int sdfType, int paramsStart) {
    vec2 e = vec2(1.0, -1.0) * 0.01; 
    return normalize(
        e.xyy * evalSDF(p + e.xyy, sdfType, paramsStart) + 
        e.yyx * evalSDF(p + e.yyx, sdfType, paramsStart) +
        e.yxy * evalSDF(p + e.yxy, sdfType, paramsStart) +
        e.xxx * evalSDF(p + e.xxx, sdfType, paramsStart)
    );
}

// =====================================================================
// CORE SDF PIPELINE
// =====================================================================
vec2 evalNodeSDF(vec3 worldPoint, int nodeIndex, int paramsStart)
{
    vec3 translation = NODE_TRANSLATION(paramsStart);
    vec3 rotation = NODE_ROTATION(paramsStart);
    vec3 elongation;
    float scale;
    getNodeElongationAndScale(paramsStart, elongation, scale);

    vec3 p_local = worldPoint - translation;
    p_local = inverseRotate3D(p_local, rotation);
    vec4 rep = NODE_REPEAT(paramsStart);
    if (rep.w != 0.0) p_local = applyRepeat(p_local, rep);
    p_local /= scale;

    vec3 add = max(elongation - vec3(1.0), vec3(0.0));
    vec3 sq  = max(min(elongation, vec3(1.0)), vec3(0.001));

    vec3 p_el = p_local - clamp(p_local, -add, add);
    vec3 p_sq = p_el / sq;

    float dist = evalSDF(p_sq, u_nodes[nodeIndex].figureType, paramsStart);
    dist *= min(min(sq.x, sq.y), sq.z);
    dist *= scale;

    return vec2(dist, float(nodeIndex));
}

vec2 operation(int paramsStart, int nodeIndex)
{
    vec2 a = NODE_OPERATION_ARGUMENT_A(paramsStart);
    vec2 b = NODE_OPERATION_ARGUMENT_B(paramsStart);
    vec2 opRes = a;

    switch (u_nodes[nodeIndex].operationType)
    {
        case OPERATION_SUBTYPE_UNION:
        {
            opRes.y = (a.x < b.x) ? a.y : b.y;
            opRes.x = min(a.x, b.x);
            gHeightNode = (a.x < b.x) ? int(a.y) : int(b.y);
            break;
        }
        case OPERATION_SUBTYPE_SUBTRACT:
        {
            opRes.y = a.y;
            opRes.x = max(a.x, -b.x);
            gHeightNode = (-b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_INTERSECT:
        {
            opRes.y = a.y;
            opRes.x = max(a.x, b.x);
            gHeightNode = (b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_SMOOTH_UNION:
        {
            opRes.y = (a.x < b.x) ? a.y : b.y;
            opRes.x = smin(a.x, b.x, NODE_OPERATION_ARGUMENT_C(paramsStart));
            gHeightNode = (a.x < b.x) ? int(a.y) : int(b.y);
            break;
        }
        case OPERATION_SUBTYPE_SMOOTH_SUBTRACT:
        {
            opRes.y = a.y;
            opRes.x = smax(a.x, -b.x, NODE_OPERATION_ARGUMENT_C(paramsStart));
            gHeightNode = (-b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_SMOOTH_INTERSECT:
        {
            opRes.y = a.y;
            opRes.x = smax(a.x, b.x, NODE_OPERATION_ARGUMENT_C(paramsStart));
            gHeightNode = (b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_CHAMBER_UNION:
        {
            float r = NODE_OPERATION_ARGUMENT_C(paramsStart);
            opRes.y = (a.x < b.x) ? a.y : b.y;
            opRes.x = min(min(a.x, b.x), (a.x - r + b.x) * sqrt(0.5));
            gHeightNode = (a.x < b.x) ? int(a.y) : int(b.y);
            break;
        }
        case OPERATION_SUBTYPE_CHAMBER_SUBTRACT:
        {
            float r = NODE_OPERATION_ARGUMENT_C(paramsStart);
            opRes.y = a.y;
            opRes.x = max(max(a.x, -b.x), (a.x + r - b.x) * sqrt(0.5));
            gHeightNode = (-b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_CHAMBER_INTERSECT:
        {
            float r = NODE_OPERATION_ARGUMENT_C(paramsStart);
            opRes.y = a.y;
            opRes.x = max(max(a.x, b.x), (a.x + r + b.x) * sqrt(0.5));
            gHeightNode = (b.x > a.x) ? int(b.y) : int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_ROUND:
        {
            float r = NODE_OPERATION_ARGUMENT_C(paramsStart);
            opRes.y = a.y;
            opRes.x = a.x - r;
            gHeightNode = int(a.y);
            break;
        }
        case OPERATION_SUBTYPE_SHELL:
        {
            float thickness = NODE_OPERATION_ARGUMENT_C(paramsStart);
            opRes.y = a.y;
            opRes.x = abs(a.x) - thickness;
            gHeightNode = int(a.y);
            break;
        }
        default:
        {
            opRes = a;
            gHeightNode = int(a.y);
            break;
        }
    }
    writeRegister(NODE_OPERATION_ARGUMENT_A_REGISTER_ID(paramsStart), opRes);
    return opRes;
}

// Карта высот по итоговому расстоянию CSG: рельеф ложится на поверхность после
// операций, узел берётся по геометрическому победителю (gHeightNode).
vec2 applyNodeHeight(vec3 worldPoint, vec2 res)
{
    int nodeIndex = gHeightNode;
    if (nodeIndex < 0 || nodeIndex >= u_nodesCount) return res;

    int paramsStart = int(u_nodes[nodeIndex].params.x);

    int hightTexID;
    vec2 hightMapOffset;
    float hightMapRotation;
    vec2 hightMapOriginalSize;
    float hightMapTilingScale;
    float hightMapDepthScale;

    bool hightMapExists = loadNodeHeightMapParams(
        paramsStart,
        hightTexID,
        hightMapOffset,
        hightMapRotation,
        hightMapOriginalSize,
        hightMapTilingScale,
        hightMapDepthScale
    );

    if (!hightMapExists || abs(hightMapDepthScale) <= 1e-4 || res.x >= abs(hightMapDepthScale) + 0.01) return res;

    vec3 translation = NODE_TRANSLATION(paramsStart);
    vec3 rotation = NODE_ROTATION(paramsStart);
    vec3 elongation;
    float scale;
    getNodeElongationAndScale(paramsStart, elongation, scale);

    vec3 add = max(elongation - vec3(1.0), vec3(0.0));
    vec3 sq  = max(min(elongation, vec3(1.0)), vec3(0.001));

    vec3 p_local = inverseRotate3D(worldPoint - translation, rotation);
    vec4 rep = NODE_REPEAT(paramsStart);
    if (rep.w != 0.0) p_local = applyRepeat(p_local, rep);
    p_local /= scale;
    vec3 p_sq = (p_local - clamp(p_local, -add, add)) / sq;

    vec3 nLocal = calcNormalBase(p_sq, u_nodes[nodeIndex].figureType, paramsStart);
    nLocal = normalize(nLocal / sq);
    vec3 n = rotate3D(nLocal, rotation);

    float height = triplanarHeight(
        u_textures,
        float(hightTexID),
        repeatWorldPoint(worldPoint, paramsStart),
        n,
        hightMapOriginalSize,
        hightMapOffset,
        hightMapRotation,
        hightMapTilingScale,
        translation,
        rotation,
        blendSharpness,
        hightMapDepthScale,
        depthOffset
    );

    res.x -= height;
    res.x *= 0.5;
    return res;
}

vec2 mapBase(vec3 point)
{
    initRegisters();
    vec2 lastRes = vec2(1e20, -1.0);
    for (int i = 0; i < u_nodesCount; i++)
    {
        int paramsStart = int(u_nodes[i].params.x);
        if (u_nodes[i].figureType != -1)
        {
            vec2 figureRes = evalNodeSDF(point, i, paramsStart);
            writeRegister(NODE_REGISTER_ID(paramsStart), figureRes);
        }
        lastRes = operation(paramsStart, i);
    }
    return applyNodeHeight(point, lastRes);
}

vec3 calcNormalGlobalEps(vec3 p, float eps)
{
    vec2 e = vec2(1.0, -1.0) * eps;
    return normalize(
        e.xyy * mapBase(p + e.xyy).x +
        e.yyx * mapBase(p + e.yyx).x +
        e.yxy * mapBase(p + e.yxy).x +
        e.xxx * mapBase(p + e.xxx).x
    );
}

// =====================================================================
// SKY / ATMOSPHERE / BACKGROUND (ALL TOGETHER)
// =====================================================================
float airMass(float s) {
    s = clamp(s, 0.0, 1.0);
    float e = degrees(asin(s));
    return 1.0 / (s + 0.50572 * pow(e + 6.07995, -1.6364));
}

vec3 sunDirection()
{
    float phi   = radians(u_skySunAzimuthDeg);
    float theta = radians(u_skySunElevationDeg);
    float cth = cos(theta);
    return normalize(vec3(cth * sin(phi), sin(theta), cth * cos(phi)));
}

void initSky() {
    gSunDir = sunDirection();
    vec3 C  = max(u_ambientLightColor, vec3(1e-3));
    vec3 Cn = C / max(max(C.r, C.g), C.b);
    gSkyBeta = SKY_TAU * u_skyAirDensity * pow(Cn, vec3(SKY_CHROMA));
    vec3  T  = exp(-gSkyBeta * airMass(gSunDir.y));
    float mx = max(max(T.r, T.g), T.b);
    gSunTrans = (T / mx) * pow(mx, 0.3);
    float h = asin(clamp(gSunDir.y, -1.0, 1.0));
    float d = smoothstep(-radians(SKY_TWILIGHT_DEG), radians(2.0), h);
    gSkyDay = d * d + 0.002;
}

vec3 hash33(vec3 p) {
    p = fract(p * vec3(.1031, .1030, .0973));
    p += dot(p, p.yxz + 33.33);
    return fract((p.xxy + p.yxx) * p.zyx);
}

vec3 starField(vec3 dir, float tm) {
    float pxAng = 2.0 * tan(0.5 * radians(u_fovYDeg)) / u_resolution.y;
    vec3 acc = vec3(0.0);
    for (int L = 0; L < 2; L++) {
        float scale = (L == 0) ? 70.0 : 160.0;
        vec3 q  = dir * scale + 17.3 * float(L);
        vec3 id = floor(q);
        vec3 h1 = hash33(id);
        if (h1.x > SKY_STAR_DENSITY) continue;
        vec3 h2 = hash33(id + 71.7);
        vec3  c     = id + 0.5 + (h2 - 0.5) * 0.5;
        float mag   = pow(h1.y, 6.0);
        float rTrue = mix(0.06, 0.22, mag);
        float rUse  = max(rTrue, pxAng * scale * 0.8);
        float d     = length(q - c);
        float core  = 1.0 - smoothstep(0.0, rUse, d);
        core *= core;
        float energy = clamp((rTrue * rTrue) / (rUse * rUse), 0.0, 1.0);
        float bright = mix(0.15, 1.0, mag) * energy;
        float tw = 1.0 - 0.4 * (0.5 + 0.5 * sin(tm * mix(0.8, 3.5, h2.z) + 6.2831853 * h1.z));
        vec3 col = mix(vec3(1.0, 0.72, 0.5), vec3(0.65, 0.78, 1.0), h2.y);
        col = mix(col, vec3(1.0), 0.4);
        acc += col * core * bright * tw;
    }
    return acc;
}

vec3 skyRadianceEx(vec3 dir, bool includeSunDisc, bool includeStars) {
    // --- Общие параметры ---
    vec3  C = u_ambientLightColor;
    float I = u_ambientLightIntensity;
    float cosSun = dot(dir, gSunDir);

    // --- Настройка, зависящая от includeStars (вычисляется один раз) ---
    float soft         = includeStars ? 0.01 : 0.30;
    float airMassFloor = includeStars ? 0.0 : 0.12;
    float horizonBlend = includeStars ? exp(min(dir.y, 0.0) * 4.0)
                                      : smoothstep(-HORIZON_FADE_LOW, HORIZON_FADE_HIGH, dir.y);

    // --- Угол места / фактор up ---
    float up = 0.5 * (dir.y + sqrt(dir.y * dir.y + soft * soft)); // smooth max(dir.y, 0)

    // --- Воздушная масса ---
    float mv = airMass(max(up, airMassFloor)); // viewer path
    float ms = airMass(gSunDir.y);             // solar path

    // --- Близость солнца / фактор низкого солнца ---
    float nearSun = pow(clamp(cosSun, 0.0, 1.0), 4.0) * exp(-3.0 * up);
    float lowSun  = 1.0 - clamp(gSunDir.y * 4.0, 0.0, 1.0); // 1 at horizon, 0 at zenith

    // --- Прямое солнечное освещение (Бера-Ламбера с угловым затуханием) ---
    float kMin = mix(LOW_SUN_K_MIN, LOW_SUN_K_MAX, lowSun);
    float k    = mix(kMin, 0.9, nearSun);
    vec3 illum = exp(-gSkyBeta * (ms - 1.0) * k);
    float mi   = max(max(illum.r, illum.g), illum.b);
    illum     *= pow(mi, -ILLUM_DESAT_EXP); // обесцвечивание ярких участков

    // Противосолнечное затухание (в направлении от солнца)
    float away = pow(clamp(-cosSun * 0.5 + 0.5, 0.0, 1.0), ANTI_SOLAR_DIM_POWER);
    illum     *= mix(1.0, mix(1.0, ANTI_SOLAR_DIM_MIN, away), lowSun);

    // --- Однократно рассеянное небесное свечение (по Рэлею) ---
    vec3 Sraw = 1.0 - exp(-gSkyBeta * mv);
    vec3 Zraw = 1.0 - exp(-gSkyBeta);
    vec3 R    = max(Sraw / max(Zraw, vec3(1e-4)), vec3(1.0)); // относительно зенита
    vec3 sky  = C * I * pow(R, vec3(SKY_HORIZON_GAIN)) * illum * gSkyDay;

    // --- Солнечный ореол / сияние ---
    float sunScale   = SUN_SCALE_FACTOR * u_LightPowerScale;
    float innerGlow  = pow(max(cosSun, 0.0), 1.0 / max(SKY_SUN_GLOW_INNER, 0.001));
    float outerGlow  = pow(max(cosSun, 0.0), 1.0 / max(SKY_SUN_GLOW, 0.001));
    sky += gSunTrans * (innerGlow * INNER_GLOW_WEIGHT + outerGlow * OUTER_GLOW_WEIGHT) * I * sunScale * gSkyDay;

    // --- Солнечный диск ---
    if (includeSunDisc) 
    {
        float cosRadius = cos(u_skySunAngRadius);
        float disc = smoothstep(cosRadius, cosRadius + DISC_FADE_WIDTH, cosSun);
        disc *= smoothstep(-0.01, 0.01, dir.y); // затухание ниже горизонта
        sky += gSunTrans * disc * SKY_SUN_DISC_EXPOSURE * I * sunScale;
    }

    // --- Отражение от грунта / смешение у горизонта ---
    vec3 zen          = C * I * gSkyDay;
    vec3 groundBounce = (zen + gSunTrans * I * GROUND_SUN_CONTRIB * max(gSunDir.y, 0.0)) * SKY_GROUND_BOUNCE;
    sky = mix(groundBounce, sky, horizonBlend);

    // --- Ночь / звёзды ---
    float lum   = dot(sky, vec3(0.2126, 0.7152, 0.0722)); // Rec.709 luminance
    float night = 1.0 - smoothstep(NIGHT_LUM_LOW, NIGHT_LUM_HIGH, lum);

    if (includeStars) 
    {
        float vis = night * smoothstep(0.0, STAR_VIS_FADE, dir.y);
        if (vis > 0.0)
            sky += starField(dir, u_time) * vis * SKY_STAR_GAIN * exp(-gSkyBeta * mv * STAR_ATTEN_EXP);
    } 
    else 
    {
        // Слабое синее фоновое освещение для путей трассировки ночью
        sky += vec3(0.8, 0.9, 1.0) * SKY_STAR_AMBIENT * night
               * smoothstep(AMBIENT_NIGHT_FADE_LOW, AMBIENT_NIGHT_FADE_HIGH, dir.y);
    }
    return sky;
}

vec3 skyBackground(vec3 dir) { return skyRadianceEx(dir, true, true); }

float aerialTransmittance(float dist) { return exp(-SKY_HAZE_DENSITY * dist); }

vec3 applyAerialPerspective(vec3 color, float dist, vec3 dir)
{
    float T = aerialTransmittance(dist);
    vec3 sunDir = sunDirection();
    float cosGamma = dot(normalize(dir), sunDir);
    float g = SKY_HG_G;
    float denom = 1.0 + g * g - 2.0 * g * cosGamma;
    float phase = (1.0 - g * g) / (4.0 * PI * pow(max(denom, 0.001), 1.5));
    vec3 inscatter = skyRadianceEx(normalize(vec3(dir.x, max(dir.y, 0.02), dir.z)), false, false)
                       * (1.0 - T) * phase;
    return color * T + inscatter;
}

float gridLine(float p, float width)
{
    float w = fwidth(p) + 1e-7;
    float d = min(fract(p), 1.0 - fract(p));
    float lw = min(max(width, w * 1.5), 0.5);
    float line = 1.0 - smoothstep(lw - w, lw + w, d);
    float fade = clamp(width / (w * 1.5), 0.0, 1.0);
    return line * fade;
}

vec3 getBackground(vec3 origin, vec3 dir, out float backgroundAlpha, bool directRay)
{
    vec3 backgroundColor = skyBackground(dir);
    backgroundAlpha = 1.0;
    float floorAlpha = 0.0;
    if (u_showFloor == 1 && dir.y < -0.001)
    {
        float t_floor = (-1.0 - origin.y) / dir.y;
        if (t_floor > 0.0)
        {
            vec2 floorPos = origin.xz + dir.xz * t_floor;
            float g1  = max(gridLine(floorPos.x,        0.02/4.0), gridLine(floorPos.y,        0.02/4.0));
            float g10 = max(gridLine(floorPos.x / 10.0, 0.012/4.0), gridLine(floorPos.y / 10.0, 0.012/4.0));
            vec3 lineColor = vec3(0.03, 0.79, 0.0);
            vec3 floorColor = vec3(0.15);
            floorColor = mix(floorColor, lineColor * 0.6, g1);
            floorColor = mix(floorColor, lineColor,       g10);
            float w = fwidth(floorPos.x) + 1e-7;
            float axisZ = 1.0 - smoothstep(0.03 - w, 0.03 + w, abs(floorPos.x));
            float axisX = 1.0 - smoothstep(0.03 - w, 0.03 + w, abs(floorPos.y));
            floorColor = mix(floorColor, vec3(0.38, 0.69, 0.94), axisZ);
            floorColor = mix(floorColor, vec3(0.88, 0.42, 0.46), axisX);
            floorAlpha = aerialTransmittance(t_floor);
            floorColor = applyAerialPerspective(floorColor, t_floor, dir);
            backgroundColor = mix(backgroundColor, floorColor, floorAlpha);
        }
    }
    if (u_transparentBackground == 1 && directRay)
    {
        backgroundAlpha = 0.0;
    }
    return backgroundColor;
}

// =====================================================================
// Baked
// =====================================================================
uniform sampler3D u_sdfVolCoarse;
uniform sampler3D u_sdfVolFine;

uniform vec3  u_coarseOriginWorld;
uniform float u_coarseVoxelSize;
uniform int   u_coarseGridRes;

uniform vec3  u_fineOriginWorld;
uniform float u_fineVoxelSize;
uniform int   u_fineGridRes;
uniform float u_fineBand;

bool inClipmap(vec3 p, vec3 originWorld, float voxelSize, int gridRes)
{
    vec3 rel = (p - originWorld) / (voxelSize * float(gridRes));
    return all(greaterThanEqual(rel, vec3(0.02))) && all(lessThanEqual(rel, vec3(0.98)));
}

// Возвращает (dBase, dShadow) из тороидального 3D-клипмапа за 1 аппаратную выборку
vec2 sampleClipmap(sampler3D vol, vec3 p, float voxelSize, int gridRes)
{
    vec3 uvw = p / (voxelSize * float(gridRes));
    return texture(vol, uvw).rg;
}

// Консервативный гибридный шаг: никогда не перелетает поверхность
vec2 mapBaseHybrid(vec3 p, out bool isExact)
{
    // 1. Детальный 128^3 клипмап (вблизи камеры)
    if (inClipmap(p, u_fineOriginWorld, u_fineVoxelSize, u_fineGridRes))
    {
        float dFine = sampleClipmap(u_sdfVolFine, p, u_fineVoxelSize, u_fineGridRes).r;
        float switchDist = 2.5 * u_fineVoxelSize;
        if (dFine <= switchDist)
        {
            isExact = true;
            return mapBase(p); // точная аналитика + heightmap у самой поверхности
        }
        if (dFine < u_fineBand * 0.9)
        {
            isExact = false;
            return vec2(max(dFine - 0.866 * u_fineVoxelSize, u_fineVoxelSize * 0.5), -1.0);
        }
    }

    // 2. Грубый 32^3 клипмап (дальние прыжки по пустому пространству)
    if (inClipmap(p, u_coarseOriginWorld, u_coarseVoxelSize, u_coarseGridRes))
    {
        float dCoarse = sampleClipmap(u_sdfVolCoarse, p, u_coarseVoxelSize, u_coarseGridRes).r;
        float margin = 0.866 * u_coarseVoxelSize;
        if (dCoarse > 2.0 * u_coarseVoxelSize)
        {
            isExact = false;
            return vec2(dCoarse - margin, -1.0);
        }
    }

    // 3. Вне клипмапов или вплотную к поверхности вне fine — точный аналитический расчёт
    isExact = true;
    return mapBase(p);
}

// =====================================================================
// MAIN
// =====================================================================
void main()
{
    initSky();

    vec2 jitter = vec2(0.0);
    if (u_sampleSeed > 0)
    {
        vec2 seed = gl_FragCoord.xy + vec2(float(u_sampleSeed) * 17.13, float(u_sampleSeed) * 91.71);
        int sx = int(ceil(sqrt(float(max(u_sampleCount, 1)))));
        int sy = (max(u_sampleCount, 1) + sx - 1) / sx;
        ivec2 cell = ivec2(u_sampleSeed % sx, u_sampleSeed / sx);
        vec2 jrand = vec2(rand(seed), rand(seed + 19.19));
        jitter = (vec2(cell) + jrand) / vec2(float(sx), float(sy)) - 0.5;
    }

    vec2 uv = v_uv * 2.0 - 1.0 + jitter * (2.0 / u_resolution);
    uv.x *= u_resolution.x / u_resolution.y;

    float fovRad = radians(u_fovYDeg);
    float focal = 1.0 / tan(0.5 * fovRad);

    vec3 rayOrigin = u_camPos;
    vec3 rayDir = normalize(vec3(uv, -focal));
    rayDir.yz *= rotate(u_camRot.x);
    rayDir.xz *= rotate(u_camRot.y);
    rayDir.xy *= rotate(u_camRot.z);

    vec3 camRight = vec3(1.0, 0.0, 0.0);
    camRight.yz *= rotate(u_camRot.x);
    camRight.xz *= rotate(u_camRot.y);
    camRight.xy *= rotate(u_camRot.z);

    if (u_nodesCount <= 0)
    {
        float bgAlphaEmpty;
        vec3 bgColEmpty = getBackground(rayOrigin, rayDir, bgAlphaEmpty, true);
        
        // MRT write for empty scene
        out_Color = vec4(bgColEmpty, bgAlphaEmpty);           // location 0
        out_HitPos_T = vec4(0.0);                             // location 1
        out_BounceState = vec4(0.0);                          // location 2
        out_GeomNormal = vec4(0.0);                           // location 3, w=hitAlpha=0
        out_RayDir_NodeId = vec4(rayDir, -1.0);               // location 4
        out_RayOrigin_MatId = vec4(rayOrigin, -1.0);          // location 5
        out_Albedo = vec4(bgColEmpty, 0.0);                   // location 6
        out_Throughput = vec4(0.0);                            // location 7

        return;
    }

    float hitAlpha = 0.0;
    int maxSteps = u_fastMode ? 64 : 256;
    float t = 0.01;
    float prevT = 0.0;
    vec3 point;
    vec2 mapData;
    float primaryConeAperture = u_fastMode ? 0.0008 : 0.0005;
    float primaryConeRadius = 0.0;

    for (int i = 0; i < maxSteps; i++)
    {
        point = rayOrigin + rayDir * t;
        bool isExact; 
        mapData = mapBaseHybrid(point, isExact);
        float dist = mapData.x;
        primaryConeRadius = t * primaryConeAperture;
        float hitThreshold = max(0.0004, primaryConeRadius * 0.05);
        if (isExact && dist < hitThreshold) { hitAlpha = 1.0; break; }
        if (t > 50.0) break;
        float stepSize = u_fastMode ? max(dist, primaryConeRadius * 0.3) : max(dist, 0.002);
        prevT = t;
        t += stepSize;
    }

    if (hitAlpha > 0.5)
    {
        // Уточнение точки попадания: cone-tracing порог оставляет точку
        // на расстоянии до hitThreshold от поверхности, что даёт кольцевой
        // бандинг, растущий с удалением от камеры. Бинарным поиском
        // сходимся к абсолютному эпсилону между последней внешней точкой
        // и точкой хита.
        float hitT;
        vec3 hitPos;
        float tA = prevT;
        float tB = t;
        for (int i = 0; i < 8; i++)
        {
            float tm = 0.5 * (tA + tB);
            float dm = mapBase(rayOrigin + rayDir * tm).x;
            if (dm < 0.0005)
                tB = tm;
            else
                tA = tm;
        }
        t = 0.5 * (tA + tB);
        hitT = t;
        hitPos = rayOrigin + rayDir * t;
        mapData = mapBase(hitPos); // важно: пересчитать, чтобы NodeId внизу соответствовал уточнённой точке

        int hitNodeId0 = int(mapData.y);
        int hitParams0 = int(u_nodes[hitNodeId0].params.x);

        // Адаптивный эпсилон: при активной карте высот градиент усредняется
        // на масштабе текселя — убирает фасеточность бликов.
        // Без карты высот поведение прежнее (0.0001)
        float normalEps = 0.0001;
        {
            int hmTex; vec2 hmOff; float hmRot; vec2 hmSize; float hmTiling; float hmDepth;
            if (loadNodeHeightMapParams(hitParams0, hmTex, hmOff, hmRot, hmSize, hmTiling, hmDepth))
            {
                float texelWorld = abs(NODE_SCALE(hitParams0))
                                 / max(hmTiling * max(hmSize.x, hmSize.y), 1e-4);
                normalEps = clamp(texelWorld * 0.5, 0.0001, 0.02);
            }
        }
        vec3 normal = calcNormalGlobalEps(hitPos, normalEps);

        // Material resolve
        vec3 albedo; int materialId;
        getNodeAlbedoAndMaterialId(hitParams0, albedo, materialId);

        // Texture + hue/colorize
        int texID; vec2 texOff; float texRot; vec2 texSize; float texTile;
        bool hasTex = loadNodeTextureParams(hitParams0, texID, texOff, texRot, texSize, texTile);
        if (hasTex) {
            vec3 tc = triplanarColor(u_textures, float(texID), repeatWorldPoint(hitPos, hitParams0), repeatRotateNormal(normal, hitParams0, repeatSectorAngle(hitPos, hitParams0)),
                                    texSize, texOff, texRot, texTile,
                                    NODE_TRANSLATION(hitParams0), NODE_ROTATION(hitParams0), blendSharpness);
            albedo = ApplyHueOrColorize(tc, albedo);
        }

        vec3 geomNormal = normal;

        // MRT WRITE - HIT
        out_Color = vec4(0.0, 0.0, 0.0, 1.0);                                                 // location 0
        out_HitPos_T = vec4(hitPos, hitT);                                      // location 1
        out_BounceState = vec4(0.0, 1e30, 0.0, prevT);                   // location 2
        out_GeomNormal = vec4(geomNormal, 1.0);                                 // location 3, w=hitAlpha=1
        out_RayDir_NodeId = vec4(rayDir, float(hitNodeId0));              // location 4
        out_RayOrigin_MatId = vec4(rayOrigin, float(materialId));         // location 5
        out_Albedo = vec4(albedo, 0.0);                                         // location 6
        out_Throughput = vec4(1.0, 1.0, 1.0, 0.0);
    }
    else
    {
        // MRT WRITE - BACKGROUND
        float bgAlpha;
        vec3 bgCol = getBackground(rayOrigin, rayDir, bgAlpha, true);
        out_Color = vec4(bgCol, bgAlpha);                       // location 0
        out_HitPos_T = vec4(0.0);                               // location 1
        out_BounceState = vec4(0.0);                            // location 2
        out_GeomNormal = vec4(0.0);                             // location 3, w=hitAlpha=0
        out_RayDir_NodeId = vec4(rayDir, -1.0);                 // location 4
        out_RayOrigin_MatId = vec4(rayOrigin, -1.0);            // location 5
        out_Albedo = vec4(bgCol, 0.0);                          // location 6
        out_Throughput = vec4(1.0, 1.0, 1.0, 0.0);       // location 7

    }
}