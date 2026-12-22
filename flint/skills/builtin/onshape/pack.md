name: onshape
title: Onshape FeatureScript basics
when: a 3D part, CAD model, Onshape, FeatureScript, phone stand, bracket, mount or robot arm
capabilities: cad.

1. Every length has units: 40 * millimeter. Angles: 15 * degree.
2. Every operation gets its own id: id + "base", id + "hole1".
3. Holes: subtract a cylinder that starts below the part and ends above it. fCylinder takes a radius, not a diameter.
4. Touching pieces stay separate until you UNION them with opBoolean.
5. X is across, Y front to back, Z up. Check the finished size against what was asked.
