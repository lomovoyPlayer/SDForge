#version 330 core
precision highp float;
precision highp sampler2DArray;

// =====================================================================
// BAKE VOLUME SHADER (Toroidal 3D Clipmap Slice Baker)
// Рендерит один Z-слой (или dirty-прямоугольник через glScissor)
// в 2D scratch FBO, после чего слой копируется в GL_TEXTURE_3D.
// =====================================================================

layout(location = 0) out vec4 out_Bake; // r = dBase, g = dShadow, b = nodeId, a = 0

uniform float u_time;
uniform ivec3 u_originVoxel;  // левый-нижний-ближний угол окна клипмапа в вокселях
uniform float u_voxelSize;    // размер одного вокселя в мировых единицах
uniform int   u_gridRes;      // разрешение сетки (32 или 128)
uniform int   u_sliceWorldZ;  // мировая Z-координата текущего запекаемого слоя (в вокселях)
uniform float u_bandMax;      // ограничение дистанции (1000.0 для coarse, 6*voxelSize для fine)

const float PI = 3.14159265358979323846;
const float depthOffset = 0.5;
const float blendSharpness = 8.0;

// LIGHTS
// =====================================================================
#define LIGHT_MAX_COUNT 16 // Максимальное кол-во источников света в сцене
const int LIGHT_EXTRA_RAY_MAX = 8; // Максимум доп. лучей площадной выборки на один источник (u_areaRayCount обрезается здесь)
uniform int u_lightCount;
uniform int u_lights[LIGHT_MAX_COUNT]; // Список источников света в сцене, каждый элемент - это индекс нода-фигуры, 
                                        // который содержит в своих параметрах информацию об источнике света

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
// Struct Node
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
// MATERIALS
// =====================================================================
// Struct Material 
struct Material
{
    float roughness; // Матовость материала, регулирует радиус конуса Cone Tracing отражений
    float metallic; // Металличность материала
    float transmission; // Прозрачность материала (для рендера стекла и других прозрачных материалов)
    float subsurface; // Глубина подповерхностного рассеивания
    vec3 sssColor; // Цвет подповерхностного рассеивания
    float ior; // Показатель преломления
    float emission; // Светимость материала (для рендера светящихся объектов)
};

#define MATERIALS_LIST_MAX_LENGTH 64 //128 // Кол-во материалов в списке материалов
uniform int u_materialsCount;
uniform Material u_materialsList[MATERIALS_LIST_MAX_LENGTH]; // Список материалов, используемых в сцене


// =====================================================================
// TEXTURES
// =====================================================================
uniform highp sampler2DArray u_textures;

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

// Функция для генерации случайной точки на сфере
vec3 randomSpherePoint(vec2 seed) {
    float z = rand(seed) * 2.0 - 1.0;
    float a = rand(seed + vec2(1.23, 4.56)) * 6.2831853;
    float r = sqrt(1.0 - z * z);
    return vec3(r * cos(a), r * sin(a), z);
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

bool loadNodeNormalMapParams(
    int paramsStart,
    out int normalMapTexID,
    out vec2 normalMapOffset,
    out float normalMapRotation,
    out vec2 normalMapOriginalSize,
    out float normalMapTilingScale
) 
{
    ivec2 normalMapInfo = getTextureInfo(paramsStart, 1);
    normalMapTexID = normalMapInfo.x;

    if (normalMapTexID == -1) {
        return false;
    }

    int normalMapParamsIdx = normalMapInfo.y;
    vec3 normalMapParams = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + normalMapParamsIdx*2, u_TBPWidth), 0).xyz;
    vec3 normalMapSizeScale = texelFetch(u_TBP, indexToCoords(paramsStart + 5 + normalMapParamsIdx*2 + 1, u_TBPWidth), 0).xyz;

    normalMapOffset = normalMapParams.xy;
    normalMapRotation = normalMapParams.z;
    normalMapOriginalSize = normalMapSizeScale.xy;
    normalMapTilingScale = normalMapSizeScale.z;

    return true;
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


// =====================================================================
// TEXTURES CALCULATIONS
//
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

vec3 sampleSDFTexture(
    sampler2DArray texArray, 
    float layerIndex,
    vec3 worldPos, 
    vec2 origTexSize, 
    vec2 texOffset, 
    float texRotation, 
    float tilingScale, 
    vec3 objOffset, 
    vec3 objRotation, 
    float radiusUV
) {
    vec3 localPos = inverseRotate3D(worldPos - objOffset, objRotation);
    vec2 localPos2D = localPos.xy; 

    if (radiusUV <= 0.001) {
        vec2 uv = calculateUV(texArray, localPos2D, origTexSize, texOffset, texRotation, tilingScale);
        return textureLod(texArray, vec3(uv, layerIndex), 0.0).rgb;
    }
    
    vec3 resultColor = vec3(0.0);
    
    vec2 offsets[5] = vec2[](
        vec2(0.0, 0.0),                  
        vec2(0.866025, 0.5),             
        vec2(-0.866025, 0.5),            
        vec2(0.866025, -0.5),            
        vec2(-0.866025, -0.5)
    );
    
    for (int i = 0; i < 5; i++) {
        vec2 offsetPos2D = localPos2D + offsets[i] * radiusUV;
        vec2 uv = calculateUV(texArray, offsetPos2D, origTexSize, texOffset, texRotation, tilingScale);
        resultColor += textureLod(texArray, vec3(uv, layerIndex), 0.0).rgb;
    }
    
    return resultColor * 0.2;
}

// ----------------------------------------------------------------------
// Трипланарное наложение текстур
//
// UV-проекции (calculateUV):
//   uvX = f(localPos.zy) — плоскость YZ, нормальная ось X, u↔Y, v↔Z
//   uvY = f(localPos.xz) — плоскость XZ, нормальная ось Y, u↔X, v↔Z
//   uvZ = f(localPos.xy) — плоскость XY, нормальная ось Z, u↔X, v↔Y
// ----------------------------------------------------------------------

vec3 getTriplanarWeights(vec3 normal, float sharpness) {
    vec3 w = pow(abs(normal), vec3(sharpness));
    return w / (w.x + w.y + w.z);   // normal нормирована → сумма > 0 всегда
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

vec3 triplanarNormal(sampler2DArray texArray, float layerIndex,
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

    vec3 tNormalX = textureLod(texArray, vec3(uvX, layerIndex), 0.0).xyz * 2.0 - 1.0;
    vec3 tNormalY = textureLod(texArray, vec3(uvY, layerIndex), 0.0).xyz * 2.0 - 1.0;
    vec3 tNormalZ = textureLod(texArray, vec3(uvZ, layerIndex), 0.0).xyz * 2.0 - 1.0;

    // Разворот касательной нормали в локальное пространство объекта:
    // tN.z (из поверхности) -> нормальная ось плоскости со знаком,
    // tN.x -> ось плоскости, давшая u;  tN.y -> ось, давшая v.
    // sign(0)=0 безопасен: при нулевой компоненте нормали вес проекции тоже 0.
    vec3 axisSign = sign(localNormal);

    vec3 finalNormalX = vec3(tNormalX.z * axisSign.x, tNormalX.y, tNormalX.x); // плоскость YZ
    vec3 finalNormalY = vec3(tNormalY.x, tNormalY.z * axisSign.y, tNormalY.y); // плоскость XZ
    vec3 finalNormalZ = vec3(tNormalZ.x, tNormalZ.y, tNormalZ.z * axisSign.z); // плоскость XY

    vec3 blendedTangentNormal = finalNormalX * blendWeights.x
                              + finalNormalY * blendWeights.y
                              + finalNormalZ * blendWeights.z;

    vec3 localResNormal = normalize(localNormal + blendedTangentNormal);
    return normalize(rotate3D(localResNormal, objRotation));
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

bool isLightNode(int nodeIndex)
{
    for (int i = 0; i < u_lightCount; i++)
    {
        if (u_lights[i] == nodeIndex) return true;
    }
    return false;
}

bool isGlassNode(int nodeIndex)
{
    int paramsStart = int(u_nodes[nodeIndex].params.x);
    int materialId = NODE_MATERIAL_ID(paramsStart);
    Material mat = u_materialsList[materialId];
    return mat.transmission > 0.001;
}

// SDF сцены для теней:
// источники света и прозрачные объекты не блокируют свет,
// но их регистры всё равно заполняются "пустотой", чтобы CSG оставался корректным.
vec2 mapShadow(vec3 point)
{
    const float FAR_DIST = 1e20;

    initRegisters();

    vec2 lastRes = vec2(FAR_DIST, -1.0);

    for (int i = 0; i < u_nodesCount; i++)
    {
        int paramsStart = int(u_nodes[i].params.x);

        if (u_nodes[i].figureType != -1)
        {
            bool ignoreForShadow = isLightNode(i) || isGlassNode(i);

            if (ignoreForShadow)
            {
                writeRegister(
                    NODE_REGISTER_ID(paramsStart),
                    vec2(FAR_DIST, -1.0)
                );
            }
            else
            {
                vec2 figureRes = evalNodeSDF(point, i, paramsStart);
                writeRegister(NODE_REGISTER_ID(paramsStart), figureRes);
            }
        }

        lastRes = operation(paramsStart, i);
    }

    return applyNodeHeight(point, lastRes);
}


// =====================================================================
// MAIN: запекание одного Z-слоя с тороидальной адресацией
// =====================================================================
void main()
{
    ivec2 slotXY = ivec2(gl_FragCoord.xy);
    if (slotXY.x >= u_gridRes || slotXY.y >= u_gridRes)
    {
        discard;
    }

    // Восстанавливаем мировую воксельную координату (wx, wy) из тороидального слота slotXY
    // для текущего окна [u_originVoxel .. u_originVoxel + u_gridRes - 1]
    ivec2 baseMod = ((u_originVoxel.xy % u_gridRes) + u_gridRes) % u_gridRes;
    ivec2 relXY   = ((slotXY - baseMod) % u_gridRes + u_gridRes) % u_gridRes;
    ivec3 worldVoxel = ivec3(u_originVoxel.xy + relXY, u_sliceWorldZ);

    vec3 worldPos = (vec3(worldVoxel) + 0.5) * u_voxelSize;

    if (u_nodesCount <= 0)
    {
        out_Bake = vec4(u_bandMax, u_bandMax, -1.0, 0.0);
        return;
    }

    vec2 base = mapBase(worldPos);
    float dShadow = mapShadow(worldPos).x;

    out_Bake = vec4(
        clamp(base.x, -u_bandMax, u_bandMax),
        clamp(dShadow, -u_bandMax, u_bandMax),
        base.y,
        0.0
    );
}
