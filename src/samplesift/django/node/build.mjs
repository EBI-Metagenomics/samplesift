/** Build a proximity hierarchy and export nodes with source memberships. */
import Supercluster from 'supercluster';
import {createReadStream, createWriteStream, writeFileSync} from 'node:fs';
import {createInterface} from 'node:readline';
import {once} from 'node:events';
import {join} from 'node:path';

const [directory, countText, zoomText, radiusText] = process.argv.slice(2);
const count = Number(countText);
const maxZoom = Number(zoomText);
const radius = Number(radiusText);
if (!directory || !Number.isInteger(count) || count < 0 || count > 50000000
    || !Number.isInteger(maxZoom) || maxZoom < 0 || maxZoom > 24 || !(radius > 0)) {
    throw new Error('Invalid build arguments');
}

const begin = performance.now();
const levels = maxZoom + 2;
const coordinates = new Float64Array(count * 2);
const keys = new Array(count);
let offset = 0;
const input = createInterface({
    input: createReadStream(join(directory, 'points.jsonl')),
    crlfDelay: Infinity,
});
for await (const line of input) {
    const [key, x, y] = JSON.parse(line);
    if (offset >= count || !Number.isFinite(x) || !Number.isFinite(y)) {
        throw new Error('Invalid source coordinates');
    }
    keys[offset] = key;
    coordinates[offset * 2] = x;
    coordinates[offset * 2 + 1] = y;
    offset++;
}
if (offset !== count) throw new Error('Input count changed');

// Generate transient GeoJSON features without retaining millions of objects.
const features = new Proxy({length: count}, {
    get(target, key) {
        if (key === 'length') return count;
        if (typeof key === 'string' && /^\d+$/.test(key)) {
            const i = Number(key);
            return {
                type: 'Feature',
                id: i,
                geometry: {
                    type: 'Point',
                    coordinates: [coordinates[i * 2], coordinates[i * 2 + 1]],
                },
                properties: {},
            };
        }
        return target[key];
    },
});
const prepared = performance.now();
const index = new Supercluster({radius, maxZoom, extent: 512});
index.load(features);
const indexed = performance.now();
const paths = new Int32Array(count * levels);
const seen = new Uint8Array(count);
const nodes = createWriteStream(join(directory, 'nodes.csv'));
let buffer = '';
let nodeCount = 0;
let clusterSequence = count;
const quote = value => value == null ? '' : `"${String(value).replaceAll('"', '""')}"`;

async function flush() {
    if (buffer && !nodes.write(buffer)) await once(nodes, 'drain');
    buffer = '';
}

async function visit(feature, first, parent, ancestors) {
    const cluster = feature.properties?.cluster === true;
    const id = cluster ? ++clusterSequence : Number(feature.id) + 1;
    const last = cluster
        ? Math.min(maxZoom, index.getClusterExpansionZoom(feature.properties.cluster_id) - 1)
        : maxZoom + 1;
    if (last < first) throw new Error('Invalid hierarchy range');
    const lineage = ancestors.slice();
    for (let z = first; z <= last; z++) lineage[z] = id;
    const [x, latitude] = feature.geometry.coordinates;
    const y = Math.max(-85.0511287798066, Math.min(85.0511287798066, latitude));
    const total = cluster ? feature.properties.point_count : 1;
    const source = cluster ? '' : quote(keys[id - 1]);
    buffer += `${id}\t${parent ?? ''}\t${first}\t${last}\t${total}\t${source}\t${x}\t${y}\n`;
    nodeCount++;
    if (buffer.length > 1048576) await flush();
    if (cluster) {
        for (const child of index.getChildren(feature.properties.cluster_id)) {
            await visit(child, last + 1, id, lineage);
        }
    } else {
        const i = id - 1;
        if (seen[i]) throw new Error('Duplicate leaf');
        seen[i] = 1;
        for (let z = 0; z < levels; z++) {
            if (!lineage[z]) throw new Error('Missing ancestor');
            paths[i * levels + z] = lineage[z];
        }
    }
}

for (const root of index.getClusters([-180, -90, 180, 90], 0)) {
    await visit(root, 0, null, []);
}
if (seen.some(value => value !== 1)) throw new Error('Hierarchy lost source samples');
await flush();
nodes.end();
await once(nodes, 'finish');

const members = createWriteStream(join(directory, 'members.csv'));
buffer = '';
for (let i = 0; i < count; i++) {
    buffer += `${quote(keys[i])}\t{${paths.subarray(i * levels, (i + 1) * levels).join(',')}}\n`;
    if (buffer.length > 1048576) {
        if (!members.write(buffer)) await once(members, 'drain');
        buffer = '';
    }
}
if (buffer && !members.write(buffer)) await once(members, 'drain');
members.end();
await once(members, 'finish');

const summary = {
    samples: count,
    nodes: nodeCount,
    levels,
    inputSeconds: (prepared - begin) / 1000,
    indexSeconds: (indexed - prepared) / 1000,
    exportSeconds: (performance.now() - indexed) / 1000,
    totalSeconds: (performance.now() - begin) / 1000,
    peakRssKiB: process.resourceUsage().maxRSS,
    builder: 'supercluster@8.0.0',
};
writeFileSync(join(directory, 'build.json'), JSON.stringify(summary, null, 2) + '\n');
console.log(JSON.stringify(summary));
